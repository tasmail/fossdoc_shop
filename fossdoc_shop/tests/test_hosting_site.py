"""The reservation on a Frappe site: the DocTypes, the real unique key, the lock and the whitelisted methods.

These tests need the dev bench (`dev-bench/run.sh test fossdoc_shop`); the rules and the races are tested without
a site in test_hosting_validate.py and test_hosting_reservation.py.
"""

from datetime import timedelta

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import now_datetime

from fossdoc_shop.hosting import api, reservation, store

SETTINGS = "Hosting Settings"
A, B = "hosting-a@example.org", "hosting-b@example.org"


def make_user(email):
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": "Hosting", "send_welcome_email": 0}
		).insert(ignore_permissions=True)


class HostingCase(FrappeTestCase):
	def setUp(self):
		for email in (A, B):
			make_user(email)
		frappe.db.delete("Hosted Domain", {"account": ["in", [A, B]]})
		frappe.db.delete("Hosted Domain", {"name": ["like", "tsthost%"]})
		frappe.set_user("Administrator")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.delete("Hosted Domain", {"name": ["like", "tsthost%"]})
		frappe.db.set_single_value(SETTINGS, "enabled", 0)
		frappe.db.commit()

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
	def test_only_enabled_is_open_to_a_guest_and_only_the_two_methods_are_whitelisted(self):
		self.assertIn(api.enabled, frappe.guest_methods)
		self.assertNotIn(api.save_cart_fields, frappe.guest_methods)
		self.assertIn(api.save_cart_fields, frappe.whitelisted)
		public = [n for n in dir(api) if callable(getattr(api, n)) and getattr(api, n) in frappe.whitelisted]
		self.assertEqual(sorted(public), ["enabled", "save_cart_fields"])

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
		self.addCleanup(frappe.db.set_single_value, SETTINGS, "max_reservations_per_account", 2)

		api.save_cart_fields("tsthost3", "Acme")

	def test_an_account_whose_email_the_server_would_not_accept_is_refused(self):
		self.turn_on()
		frappe.db.set_value("User", A, "email", "bad name@example.org")
		self.addCleanup(frappe.db.set_value, "User", A, "email", A)
		frappe.set_user(A)

		with self.assertRaises(frappe.ValidationError):
			api.save_cart_fields("tsthost1", "Acme")
		self.assertFalse(frappe.db.exists("Hosted Domain", "tsthost1"))
