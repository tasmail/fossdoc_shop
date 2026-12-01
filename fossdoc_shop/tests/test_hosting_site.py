"""The reservation on a Frappe site: the DocTypes, the real unique key, the lock and the whitelisted methods.

These tests need the dev bench (`dev-bench/run.sh test fossdoc_shop`); the rules and the races are tested without
a site in test_hosting_validate.py and test_hosting_reservation.py.
"""

import threading
from datetime import timedelta
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import now_datetime

from fossdoc_shop.hosting import api, namecheck, reservation, store

SETTINGS = "Hosting Settings"
A, B = "hosting-a@example.org", "hosting-b@example.org"


def make_user(email):
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": "Hosting", "send_welcome_email": 0}
		).insert(ignore_permissions=True)


class HostingCase(FrappeTestCase):
	def setUp(self):
		# no real network: a name is free in DNS unless a test puts it into `self.dns`
		self.dns = {}
		self.dns_calls = []

		def resolve(domain):
			self.dns_calls.append(domain)
			return self.dns.get(domain.split(".")[0], namecheck.FREE)

		patcher = patch.object(namecheck, "lookup", resolve)
		patcher.start()
		self.addCleanup(patcher.stop)
		for email in (A, B):
			make_user(email)
		frappe.db.delete("Hosted Domain", {"account": ["in", [A, B]]})
		frappe.db.delete("Hosted Domain", {"name": ["like", "tsthost%"]})
		frappe.set_user("Administrator")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.delete("Hosted Domain", {"name": ["like", "tsthost%"]})
		frappe.db.set_single_value(SETTINGS, "enabled", 0)
		frappe.db.set_single_value(SETTINGS, "max_reservations_per_account", 2)
		frappe.db.commit()  # the reservation commits by itself, so the settings are put back for good
		from fossdoc_shop.tests.hosting_case import forget_defaulted_settings

		forget_defaulted_settings()

	def turn_on(self):
		frappe.db.set_single_value(SETTINGS, "enabled", 1)


class TestDocTypes(HostingCase):
	def test_hosted_domain_is_named_by_the_subdomain_keeps_no_history_and_is_for_system_managers_only(self):
		meta = frappe.get_meta("Hosted Domain")

		self.assertEqual(meta.autoname, "field:subdomain")
		self.assertFalse(meta.track_changes)
		self.assertEqual(meta.get_field("status").options.split("\n"), list(reservation.STATUSES))
		self.assertEqual([p.role for p in meta.permissions], ["System Manager"])
		self.assertFalse(any(p.delete for p in meta.permissions))
		for name in (
			"subdomain",
			"status",
			"expires_at",
			"account",
			"customer",
			"org_name",
			"admin_email",
			"first_order",
		):
			self.assertIsNotNone(meta.get_field(name), name)

	def test_the_settings_are_off_by_default_with_the_limits_of_the_plan(self):
		meta = frappe.get_meta(SETTINGS)

		self.assertEqual(meta.get_field("enabled").default, "0")
		self.assertEqual(meta.get_field("reservation_minutes").default, "30")
		self.assertEqual(meta.get_field("max_reservations_per_account").default, "2")
		self.assertEqual(store.settings()["minutes"], 30)
		self.assertEqual(store.settings()["limit"], 2)

	def test_the_settings_refuse_a_zero_and_the_account_is_indexed(self):
		doc = frappe.get_doc(SETTINGS)
		doc.reservation_minutes = 0
		with self.assertRaises(frappe.ValidationError):
			doc.save()
		doc.reservation_minutes = 30
		doc.max_reservations_per_account = 0
		with self.assertRaises(frappe.ValidationError):
			doc.save()
		self.assertTrue(frappe.get_meta("Hosted Domain").get_field("account").search_index)
		perms = frappe.get_meta(SETTINGS).permissions
		self.assertFalse(any(p.delete or p.share or p.print or p.email for p in perms))

	def test_the_reserved_names_are_a_setting_with_the_defaults_and_are_checked_on_save(self):
		meta = frappe.get_meta(SETTINGS)
		for gone in ("image_tag", "web_tag"):
			self.assertIsNone(
				meta.get_field(gone), gone
			)  # the shop knows nothing about the images of the hosting
		self.assertEqual(meta.get_field("reserved_names").fieldtype, "Small Text")
		self.assertEqual(
			namecheck.parse_names(meta.get_field("reserved_names").default), ("forum", "site-qa")
		)
		doc = frappe.get_doc(SETTINGS)
		doc.reserved_names = "Forum, site-qa\n  billing  \nbilling"
		doc.save()
		self.assertEqual(store.settings()["reserved_names"], ("forum", "site-qa", "billing"))
		for bad in ("bad name!", "-x", "a.b", "ünï"):
			doc = frappe.get_doc(SETTINGS)
			doc.reserved_names = bad
			with self.subTest(bad), self.assertRaises(frappe.ValidationError):
				doc.save()
		doc = frappe.get_doc(SETTINGS)
		doc.reserved_names = ""
		doc.save()
		self.assertEqual(store.settings()["reserved_names"], ())  # saved empty is empty: the owner's choice

	def test_a_guest_and_a_customer_cannot_read_a_reservation(self):
		frappe.get_doc(
			{"doctype": "Hosted Domain", "subdomain": "tsthost1", "account": A, "admin_email": A}
		).insert()

		for user in ("Guest", A):
			frappe.set_user(user)
			self.assertFalse(frappe.has_permission("Hosted Domain", "read"), user)

	def test_a_second_row_with_the_same_name_is_refused_by_the_database(self):
		frappe.get_doc({"doctype": "Hosted Domain", "subdomain": "tsthost1"}).insert()

		with self.assertRaises((frappe.DuplicateEntryError, frappe.UniqueValidationError)):
			frappe.get_doc({"doctype": "Hosted Domain", "subdomain": "tsthost1"}).insert()

	def test_no_version_row_keeps_the_administrator_email(self):
		doc = frappe.get_doc({"doctype": "Hosted Domain", "subdomain": "tsthost1", "admin_email": A}).insert()
		doc.org_name = "Changed"
		doc.save()

		self.assertEqual(
			frappe.db.count("Version", {"ref_doctype": "Hosted Domain", "docname": "tsthost1"}), 0
		)


class TestFrappeStore(HostingCase):
	def reserve(self, account, name="tsthost1", now=None, **more):
		return reservation.reserve(
			store.FrappeStore(),
			account=account,
			subdomain=name,
			org_name="Acme",
			admin_email=account,
			now=now or now_datetime(),
			**more,
		)

	def test_a_name_is_reserved_renewed_refused_to_another_and_taken_over_when_expired(self):
		now = now_datetime()
		self.assertEqual(self.reserve(A, now=now).kind, reservation.DONE)
		self.assertEqual(self.reserve(A, now=now).kind, reservation.DONE)
		self.assertEqual(self.reserve(B, now=now).kind, reservation.TAKEN)

		out = self.reserve(B, now=now + timedelta(minutes=31))

		self.assertEqual(out.kind, reservation.DONE)
		self.assertEqual(frappe.db.get_value("Hosted Domain", "tsthost1", "account"), B)

	def test_the_limit_is_counted_by_the_database(self):
		self.assertEqual(self.reserve(A, "tsthost1").kind, reservation.DONE)
		self.assertEqual(self.reserve(A, "tsthost2").kind, reservation.DONE)
		self.assertEqual(self.reserve(A, "tsthost3").kind, reservation.LIMIT)

	def test_an_insert_of_an_existing_name_raises_duplicate(self):
		self.reserve(A)

		with self.assertRaises(reservation.Duplicate):
			store.FrappeStore().insert({"name": "tsthost1", "status": "reserved", "account": B})

	def test_the_lock_of_the_account_is_released_after_the_work_and_after_an_error(self):
		def explode():
			raise ZeroDivisionError

		fake = store.FrappeStore()
		with fake.transaction(A):
			self.assertEqual(frappe.db.sql("SELECT IS_FREE_LOCK(%s)", (store.lock_key(A),))[0][0], 0)
		self.assertEqual(frappe.db.sql("SELECT IS_FREE_LOCK(%s)", (store.lock_key(A),))[0][0], 1)
		with self.assertRaises(ZeroDivisionError), fake.transaction(A):
			explode()
		self.assertEqual(frappe.db.sql("SELECT IS_FREE_LOCK(%s)", (store.lock_key(A),))[0][0], 1)


class TestApi(HostingCase):
	def setUp(self):
		super().setUp()
		# the cart of the customer is made in tests/test_hosting_cart.py; here only the reservation is checked
		for target, value in (
			("open_cart_quotation", "QTN-NONE"),
			("quotation_has_rental", True),
			("quotation_rental_qty", 3),
		):
			patcher = patch.object(api.cart, target, return_value=value)
			patcher.start()
			self.addCleanup(patcher.stop)

	def test_only_enabled_is_open_to_a_guest_and_only_the_three_methods_are_whitelisted(self):
		self.assertIn(api.enabled, frappe.guest_methods)
		self.assertNotIn(api.save_cart_fields, frappe.guest_methods)
		self.assertIn(api.save_cart_fields, frappe.whitelisted)
		public = [n for n in dir(api) if callable(getattr(api, n)) and getattr(api, n) in frappe.whitelisted]
		self.assertEqual(
			sorted(public),
			[
				"choose_name",
				"clear_cart_marker",
				"enabled",
				"my_servers",
				"save_cart_fields",
				"save_cart_topup",
			],
		)
		self.assertNotIn(api.choose_name, frappe.guest_methods)
		for closed in (api.my_servers, api.save_cart_topup, api.clear_cart_marker):
			self.assertNotIn(closed, frappe.guest_methods)

	def test_enabled_follows_the_switch_and_is_off_by_default(self):
		frappe.set_user("Guest")
		self.assertIs(api.enabled(), False)
		frappe.set_user("Administrator")
		self.turn_on()
		frappe.set_user("Guest")
		self.assertIs(api.enabled(), True)

	def test_nothing_is_reserved_while_the_switch_is_off(self):
		frappe.set_user(A)

		with self.assertRaises(frappe.ValidationError):
			api.save_cart_fields("tsthost1", "Acme")
		self.assertFalse(frappe.db.exists("Hosted Domain", "tsthost1"))

	def test_a_guest_cannot_reserve(self):
		self.turn_on()
		frappe.set_user("Guest")

		with self.assertRaises(frappe.PermissionError):
			api.save_cart_fields("tsthost1", "Acme")

	def test_a_customer_reserves_and_gets_only_the_normalised_values_back(self):
		self.turn_on()
		frappe.set_user(A)

		result = api.save_cart_fields("tsthost1", "«Ромашка» Мар’яна")

		self.assertEqual(sorted(result), ["expires_at", "org_name", "subdomain"])
		self.assertEqual(result["org_name"], '"Ромашка" Мар\'яна')
		self.assertNotIn(A, str(result))
		row = frappe.db.get_value(
			"Hosted Domain", "tsthost1", ["status", "account", "admin_email", "org_name"], as_dict=1
		)
		self.assertEqual((row.status, row.account, row.admin_email), ("reserved", A, A))
		self.assertEqual(row.org_name, '"Ромашка" Мар\'яна')

	def test_a_reserved_name_of_the_setting_is_refused_and_asks_no_dns(self):
		self.turn_on()
		frappe.set_user(A)
		for name in ("site-qa", "forum", "qa", "admin"):
			with self.subTest(name), self.assertRaises(frappe.ValidationError):
				api.save_cart_fields(name, "Acme")
		self.assertEqual(self.dns_calls, [])
		self.assertFalse(frappe.db.exists("Hosted Domain", "site-qa"))
		frappe.db.set_single_value(SETTINGS, "reserved_names", "tsthost9")
		with self.assertRaises(frappe.ValidationError):
			api.save_cart_fields("tsthost9", "Acme")
		api.save_cart_fields("site-qa-x", "Acme")  # only the names of the list, not what starts with them

	def test_a_name_that_answers_in_dns_is_refused_and_one_that_does_not_is_kept(self):
		self.turn_on()
		frappe.set_user(A)
		self.dns["tsthost1"] = namecheck.TAKEN

		with self.assertRaises(frappe.ValidationError):
			api.save_cart_fields("tsthost1", "Acme")

		self.assertFalse(frappe.db.exists("Hosted Domain", "tsthost1"))  # nothing is held for a taken name
		api.save_cart_fields("tsthost2", "Acme")
		self.assertEqual(self.dns_calls, ["tsthost1.fossdoc.com", "tsthost2.fossdoc.com"])
		self.assertEqual(frappe.db.get_value("Hosted Domain", "tsthost2", "dns_check"), "")

	def test_a_lookup_that_failed_keeps_the_name_and_marks_it_for_the_owner(self):
		self.turn_on()
		frappe.set_user(A)
		self.dns["tsthost1"] = namecheck.UNKNOWN

		api.save_cart_fields("tsthost1", "Acme")

		self.assertEqual(
			frappe.db.get_value("Hosted Domain", "tsthost1", ["status", "dns_check"]), ("reserved", "unknown")
		)
		self.dns["tsthost1"] = namecheck.FREE  # the next save sees the name free: the mark goes
		api.save_cart_fields("tsthost1", "Acme")
		self.assertEqual(frappe.db.get_value("Hosted Domain", "tsthost1", "dns_check"), "")

	def test_a_bad_name_a_bad_organisation_and_a_taken_name_are_refused_without_a_row(self):
		self.turn_on()
		frappe.set_user(A)
		for name, org in (
			("Acme1", "Acme"),
			("tsthost1", "A"),
			("www", "Acme"),
			("a" * 53, "Acme"),
			("abcd", "Acme"),
		):
			with self.assertRaises(frappe.ValidationError):
				api.save_cart_fields(name, org)
		api.save_cart_fields("tsthost1", "Acme")
		frappe.set_user(B)

		with self.assertRaises(frappe.ValidationError):
			api.save_cart_fields("tsthost1", "Other")

		self.assertEqual(frappe.db.get_value("Hosted Domain", "tsthost1", "account"), A)
		self.assertEqual(frappe.db.count("Hosted Domain", {"name": ["like", "tsthost%"]}), 1)

	def test_the_third_reservation_of_an_account_is_refused_and_the_limit_is_a_setting(self):
		self.turn_on()
		frappe.set_user(A)
		api.save_cart_fields("tsthost1", "Acme")
		api.save_cart_fields("tsthost2", "Acme")

		with self.assertRaises(frappe.ValidationError):
			api.save_cart_fields("tsthost3", "Acme")
		frappe.db.set_single_value(SETTINGS, "max_reservations_per_account", 3)

		api.save_cart_fields("tsthost3", "Acme")

	def test_an_account_whose_email_the_server_would_not_accept_is_refused(self):
		self.turn_on()
		frappe.db.set_value("User", A, "email", "bad name@example.org")
		self.addCleanup(frappe.db.set_value, "User", A, "email", A)
		frappe.set_user(A)

		with self.assertRaises(frappe.ValidationError):
			api.save_cart_fields("tsthost1", "Acme")
		self.assertFalse(frappe.db.exists("Hosted Domain", "tsthost1"))


class TestTwoConnections(HostingCase):
	"""Real races: every worker has its own connection to MariaDB, so the unique key, FOR UPDATE and GET_LOCK decide."""

	USERS = tuple(f"hosting-race{i}@example.org" for i in range(8))

	def setUp(self):
		super().setUp()
		for email in self.USERS:
			make_user(email)
		frappe.db.commit()

	def tearDown(self):
		super().tearDown()
		for email in self.USERS:
			frappe.delete_doc("User", email, force=True, ignore_permissions=True)
		frappe.db.commit()

	def race(self, jobs):
		"""jobs: (account, name) pairs, started together, each on a connection of its own; the outcomes."""
		site, sites_path = frappe.local.site, frappe.local.sites_path
		now = now_datetime()
		start = threading.Barrier(len(jobs))
		results, errors = [None] * len(jobs), []

		def work(i, account, name):
			try:
				frappe.init(site=site, sites_path=sites_path)
				frappe.connect()
				frappe.set_user("Administrator")
				start.wait()
				results[i] = reservation.reserve(
					store.FrappeStore(),
					account=account,
					subdomain=name,
					org_name="Acme",
					admin_email=account,
					now=now,
				)
			except Exception as error:  # noqa: BLE001 - a worker that fails must fail the test
				errors.append(repr(error))
			finally:
				frappe.destroy()

		threads = [threading.Thread(target=work, args=(i, *job)) for i, job in enumerate(jobs)]
		for thread in threads:
			thread.start()
		for thread in threads:
			thread.join(timeout=60)
		self.assertEqual(errors, [])
		return [r.kind for r in results]

	def test_accounts_claiming_one_new_name_on_separate_connections_one_wins(self):
		kinds = self.race([(email, "tsthost1") for email in self.USERS])

		self.assertEqual(kinds.count(reservation.DONE), 1)
		self.assertEqual(kinds.count(reservation.TAKEN), len(self.USERS) - 1)
		frappe.db.rollback()  # the main connection sees the committed rows again
		self.assertEqual(frappe.db.count("Hosted Domain", {"name": "tsthost1"}), 1)

	def test_accounts_taking_over_one_expired_row_on_separate_connections_one_wins(self):
		frappe.get_doc(
			{
				"doctype": "Hosted Domain",
				"subdomain": "tsthost1",
				"status": "reserved",
				"account": A,
				"expires_at": now_datetime() - timedelta(hours=1),
			}
		).insert()
		frappe.db.commit()

		kinds = self.race([(email, "tsthost1") for email in self.USERS])

		self.assertEqual(kinds.count(reservation.DONE), 1)
		frappe.db.rollback()
		self.assertIn(frappe.db.get_value("Hosted Domain", "tsthost1", "account"), self.USERS)

	def test_one_account_claiming_many_names_on_separate_connections_never_passes_the_limit(self):
		kinds = self.race([(self.USERS[0], f"tsthost{i}") for i in range(1, 7)])

		self.assertEqual(kinds.count(reservation.DONE), 2)
		self.assertEqual(kinds.count(reservation.LIMIT), 4)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("Hosted Domain", {"account": self.USERS[0]}), 2)

	def test_one_account_pressing_twice_at_once_on_separate_connections_holds_one_row(self):
		kinds = self.race([(self.USERS[0], "tsthost1")] * 6)

		self.assertEqual(kinds, [reservation.DONE] * 6)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("Hosted Domain", {"name": "tsthost1"}), 1)

	def test_an_expired_own_row_cannot_be_renewed_over_the_limit_on_separate_connections(self):
		old = now_datetime() - timedelta(hours=1)
		for name in ("tsthost1", "tsthost2", "tsthost3"):
			frappe.get_doc(
				{"doctype": "Hosted Domain", "subdomain": name, "account": self.USERS[0], "expires_at": old}
			).insert()
		frappe.db.commit()

		kinds = self.race([(self.USERS[0], name) for name in ("tsthost1", "tsthost2", "tsthost3")])

		self.assertEqual(kinds.count(reservation.DONE), 2)
		self.assertEqual(kinds.count(reservation.LIMIT), 1)
		frappe.db.rollback()
		live = frappe.db.count(
			"Hosted Domain", {"account": self.USERS[0], "expires_at": [">", now_datetime()]}
		)
		self.assertEqual(live, 2)
