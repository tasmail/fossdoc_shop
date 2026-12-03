"""The hosting fields of the cart and of the order (plan M2): the fields, their copy by the mapper, the values that
`save_cart_fields` keeps on the cart, the check of the Sales Order and the freeze after a Payment Request.

These tests need the dev bench (`dev-bench/run.sh test fossdoc_shop`).
"""

from datetime import timedelta
from typing import ClassVar
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, now_datetime, nowdate

from fossdoc_shop.hosting import api, cart, store

SETTINGS = "Hosting Settings"
A, B = "hostcart-a@example.org", "hostcart-b@example.org"
RENTAL = cart.RENTAL_ITEM
GOOD = "tstcart-acme"


def make_user(email):
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": "Cart", "send_welcome_email": 0}
		).insert(ignore_permissions=True)


def make_item(code):
	if frappe.db.exists("Item", code):
		return
	frappe.get_doc(
		{
			"doctype": "Item",
			"item_code": code,
			"item_name": code,
			"item_group": frappe.db.get_value("Item Group", {"is_group": 0}, "name"),
			"stock_uom": "Nos",
			"is_stock_item": 0,
		}
	).insert(ignore_permissions=True)


def make_customer():
	name = "Hosting Cart Customer"
	if not frappe.db.exists("Customer", name):
		frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": name,
				"customer_type": "Company",
				"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}, "name"),
				"territory": frappe.db.get_value("Territory", {"is_group": 0}, "name"),
			}
		).insert(ignore_permissions=True)
	return name


def reserve(name, account, org="Acme", status="reserved", minutes=30, email=None):
	"""A row of Hosted Domain as `reservation.reserve` leaves it."""
	frappe.get_doc(
		{
			"doctype": "Hosted Domain",
			"subdomain": name,
			"status": status,
			"account": account,
			"org_name": org,
			"admin_email": email or account,
			"expires_at": now_datetime() + timedelta(minutes=minutes),
		}
	).insert(ignore_permissions=True)


class CartCase(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.a_row_exists("Company"):
			# a bare dev site: the company, the item groups and the fiscal year that ERPNext's own tests start from
			from erpnext.setup.utils import before_tests

			before_tests()

	def setUp(self):
		for email in (A, B):
			make_user(email)
		for item in (RENTAL, "FD-SEAT"):
			make_item(item)
		self.customer = make_customer()
		frappe.set_user("Administrator")
		self.clean()

	def tearDown(self):
		frappe.set_user("Administrator")
		self.clean()
		frappe.db.set_single_value(SETTINGS, "enabled", 0)
		frappe.db.commit()  # the reservation commits by itself, so the settings are put back for good

	def clean(self):
		for order in frappe.get_all(
			"Sales Order", filters={"hosting_subdomain": ["like", "tstcart%"]}, pluck="name"
		):
			frappe.delete_doc("Sales Order", order, force=True, ignore_permissions=True)
		for order in frappe.get_all("Sales Order", filters={"contact_email": ["in", [A, B]]}, pluck="name"):
			frappe.delete_doc("Sales Order", order, force=True, ignore_permissions=True)
		frappe.db.delete("Hosted Domain", {"name": ["like", "tstcart%"]})
		frappe.db.delete("Quotation Item", {"parent": ["in", self.cart_names()]})
		frappe.db.delete("Quotation", {"name": ["in", self.cart_names()]})

	def cart_names(self):
		return frappe.get_all("Quotation", filters={"contact_email": ["in", [A, B]]}, pluck="name") or [""]

	def turn_on(self):
		frappe.db.set_single_value(SETTINGS, "enabled", 1)

	def make_cart(self, user=A, items=((RENTAL, 3),), **fields):
		"""An open cart as Webshop makes it (order type, the e-mail of the user in contact_email)."""
		doc = frappe.get_doc(
			{
				"doctype": "Quotation",
				"quotation_to": "Customer",
				"party_name": self.customer,
				"order_type": "Sales",
				"contact_email": user,
				"valid_till": add_days(nowdate(), 30),
				"items": [{"item_code": code, "qty": qty, "rate": 10} for code, qty in items],
				**fields,
			}
		)
		doc.flags.ignore_mandatory = True
		doc.insert(ignore_permissions=True)
		# Webshop wants a Website Item for every row of a cart: the type is set after the insert, as it is not the subject
		frappe.db.set_value("Quotation", doc.name, "order_type", cart.CART_ORDER_TYPE)
		doc.reload()
		return doc

	def submit_cart(self, quotation):
		"""Webshop submits the cart when the order is placed; it wants Website Items for the rows of a cart (its own
		rule, not the subject here), so the quotation is submitted as a plain one and then is a cart again."""
		frappe.db.set_value("Quotation", quotation.name, "order_type", "Sales")
		quotation.reload()
		quotation.flags.ignore_permissions = True
		quotation.submit()
		frappe.db.set_value("Quotation", quotation.name, "order_type", cart.CART_ORDER_TYPE)

	def order(self, items=((RENTAL, 3),), order_type=cart.CART_ORDER_TYPE, **fields):
		"""A Sales Order in memory (not saved): the check reads the document, the rows of Hosted Domain and the user."""
		doc = frappe.get_doc(
			{
				"doctype": "Sales Order",
				"customer": self.customer,
				"order_type": order_type,
				"items": [{"item_code": code, "qty": qty} for code, qty in items],
				**fields,
			}
		)
		doc.set("__islocal", not fields.get("name"))  # what insert() does before the hooks run
		return doc

	def good(self, **fields):
		values = {
			"hosting_subdomain": GOOD,
			"hosting_org_name": "Acme",
			"hosting_admin_email": A,
			"contact_email": A,
			**fields,
		}
		return self.order(**values)


class TestFields(CartCase):
	def test_the_same_fields_are_on_the_quotation_and_the_sales_order_and_are_copied_by_the_mapper(self):
		for doctype in ("Quotation", "Sales Order"):
			meta = frappe.get_meta(doctype)
			for name in cart.FIELDS:
				field = meta.get_field(name)
				self.assertIsNotNone(field, (doctype, name))
				self.assertFalse(field.no_copy, (doctype, name))  # the mapper copies a same-named field
		self.assertEqual(frappe.get_meta("Sales Order").get_field(cart.SUBDOMAIN).options, "Hosted Domain")
		self.assertEqual(
			frappe.get_meta("Sales Order").get_field(cart.STATE).options.split("\n"),
			["", *cart.STATES],
		)

	def test_creating_the_fields_again_changes_nothing(self):
		before = frappe.db.count("Custom Field", {"dt": ["in", ["Quotation", "Sales Order"]]})

		cart.ensure_fields()

		self.assertEqual(
			frappe.db.count("Custom Field", {"dt": ["in", ["Quotation", "Sales Order"]]}), before
		)

	def test_the_install_and_the_migration_create_them(self):
		from fossdoc_shop import hooks

		self.assertIn("fossdoc_shop.hosting.cart.ensure_fields", hooks.after_install)
		self.assertIn("fossdoc_shop.hosting.cart.ensure_fields", hooks.after_migrate)

	def test_the_standard_mapper_copies_the_values_of_the_quotation_to_the_sales_order_without_a_hook(self):
		from erpnext.selling.doctype.quotation.quotation import _make_sales_order

		reserve(GOOD, A)
		quotation = self.make_cart(hosting_subdomain=GOOD, hosting_org_name="Acme", hosting_admin_email=A)
		self.submit_cart(quotation)

		order = _make_sales_order(quotation.name, ignore_permissions=True)

		self.assertEqual(
			(order.hosting_subdomain, order.hosting_org_name, order.hosting_admin_email), (GOOD, "Acme", A)
		)
		self.assertEqual(order.order_type, cart.CART_ORDER_TYPE)  # the check below keys on it
		# no hook copies the fields; the only hosting hook of the Quotation resets the marker (TestMarkerReset)
		hooks = str(frappe.get_hooks("doc_events")["Quotation"]).replace(
			"hosting.cart.reset_topup_marker", ""
		)
		self.assertNotIn("hosting", hooks)


class TestSaveCartFields(CartCase):
	def setUp(self):
		super().setUp()
		self.turn_on()

	def test_the_values_are_kept_on_the_open_cart_with_the_email_of_the_session_user(self):
		quotation = self.make_cart(A)
		other = self.make_cart(B)
		frappe.set_user(A)

		api.save_cart_fields("tstcart-acme", "«Ромашка»", lang="uk")

		row = frappe.db.get_value(
			"Quotation", quotation.name, [cart.SUBDOMAIN, cart.ORG_NAME, cart.ADMIN_EMAIL], as_dict=True
		)
		self.assertEqual((row.hosting_subdomain, row.hosting_org_name), ("tstcart-acme", '"Ромашка"'))
		self.assertEqual(row.hosting_admin_email, A)
		self.assertIsNone(
			frappe.db.get_value("Quotation", other.name, cart.SUBDOMAIN)
		)  # another cart is untouched

	def test_the_request_cannot_carry_an_email_so_a_foreign_address_is_never_stored(self):
		self.make_cart(A)
		frappe.set_user(A)

		with self.assertRaises(TypeError):
			api.save_cart_fields("tstcart-acme", "Acme", admin_email="victim@example.org")
		with self.assertRaises(TypeError):
			api.save_cart_fields("tstcart-acme", "Acme", hosting_admin_email="victim@example.org")
		self.assertFalse(frappe.db.exists("Hosted Domain", "tstcart-acme"))

	def test_the_email_is_the_account_even_when_the_form_was_sent_by_another_cart_user_name(self):
		quotation = self.make_cart(B)
		frappe.db.set_value("User", B, "email", "hostcart-b@example.org")
		frappe.set_user(B)

		api.save_cart_fields("tstcart-bee", "Bee")

		self.assertEqual(frappe.db.get_value("Quotation", quotation.name, cart.ADMIN_EMAIL), B)
		self.assertEqual(frappe.db.get_value("Hosted Domain", "tstcart-bee", "admin_email"), B)

	def test_without_a_cart_or_without_the_rental_in_it_nothing_is_reserved(self):
		frappe.set_user(A)
		with self.assertRaises(frappe.ValidationError):
			api.save_cart_fields("tstcart-acme", "Acme")
		frappe.set_user("Administrator")
		self.make_cart(A, items=(("FD-SEAT", 2),))
		frappe.set_user(A)

		with self.assertRaises(frappe.ValidationError):
			api.save_cart_fields("tstcart-acme", "Acme")
		self.assertFalse(frappe.db.exists("Hosted Domain", "tstcart-acme"))

	def test_a_refused_name_leaves_the_cart_as_it_was(self):
		quotation = self.make_cart(A)
		frappe.set_user(A)

		for name in ("Bad_Name", "abcd", "www"):
			with self.assertRaises(frappe.ValidationError):
				api.save_cart_fields(name, "Acme")

		self.assertIsNone(frappe.db.get_value("Quotation", quotation.name, cart.SUBDOMAIN))

	def test_a_taken_name_is_refused_and_does_not_replace_the_name_of_the_cart(self):
		quotation = self.make_cart(B)
		frappe.set_user(B)
		api.save_cart_fields("tstcart-first", "Bee")
		frappe.set_user("Administrator")
		reserve("tstcart-taken", A)
		frappe.set_user(B)

		with self.assertRaises(frappe.ValidationError):
			api.save_cart_fields("tstcart-taken", "Bee")

		self.assertEqual(frappe.db.get_value("Quotation", quotation.name, cart.SUBDOMAIN), "tstcart-first")

	def test_a_new_name_lets_the_old_reservation_of_the_cart_end_so_it_does_not_count_to_the_limit(self):
		self.make_cart(A)
		frappe.set_user(A)

		for name in ("tstcart-one", "tstcart-two", "tstcart-three"):
			api.save_cart_fields(name, "Acme")  # a limit of two live names would refuse the third

		live = frappe.db.count(
			"Hosted Domain", {"account": A, "status": "reserved", "expires_at": [">", now_datetime()]}
		)
		self.assertEqual(live, 1)
		self.assertEqual(frappe.db.count("Hosted Domain", {"account": A}), 3)  # no row is deleted

	def test_a_name_change_at_the_limit_is_not_refused_because_of_the_carts_own_old_name(self):
		self.make_cart(A)
		frappe.set_user(A)
		api.save_cart_fields("tstcart-one", "Acme")
		frappe.set_user("Administrator")
		reserve("tstcart-other", A)  # the account now holds 2 live reservations: the limit
		frappe.set_user(A)

		api.save_cart_fields("tstcart-two", "Acme")

		live = frappe.get_all(
			"Hosted Domain",
			filters={"account": A, "status": "reserved", "expires_at": [">", now_datetime()]},
			pluck="name",
		)
		self.assertEqual(sorted(live), ["tstcart-other", "tstcart-two"])

	def test_the_cart_is_found_by_the_customers_of_the_user_when_he_has_a_contact(self):
		quotation = self.make_cart(A)
		self.assertEqual(cart.open_cart_quotation(A), quotation.name)  # no contact: the e-mail decides
		contact = frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": "Cart",
				"email_ids": [{"email_id": A, "is_primary": 1}],
				"links": [{"link_doctype": "Customer", "link_name": self.customer}],
			}
		).insert(ignore_permissions=True)
		self.addCleanup(frappe.delete_doc, "Contact", contact.name, force=True)

		self.assertEqual(cart.cart_parties(A), [self.customer])
		self.assertEqual(cart.open_cart_quotation(A), quotation.name)
		frappe.db.set_value("Quotation", quotation.name, "party_name", "Another Customer")
		self.assertIsNone(cart.open_cart_quotation(A))  # a cart of a customer that is not his

	def test_the_cart_of_a_user_who_was_a_lead_is_found(self):
		quotation = self.make_cart(A)
		lead = frappe.get_doc({"doctype": "Lead", "first_name": "Cart", "email_id": A}).insert(
			ignore_permissions=True
		)
		self.addCleanup(frappe.delete_doc, "Lead", lead.name, force=True)
		contact = frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": "Cart",
				"email_ids": [{"email_id": A, "is_primary": 1}],
				# the Customer of the account is linked too: the lookup by the Customers alone found no cart
				"links": [
					{"link_doctype": "Lead", "link_name": lead.name},
					{"link_doctype": "Customer", "link_name": self.customer},
				],
			}
		).insert(ignore_permissions=True)
		self.addCleanup(frappe.delete_doc, "Contact", contact.name, force=True)
		frappe.db.set_value("Quotation", quotation.name, {"quotation_to": "Lead", "party_name": lead.name})

		self.assertEqual(cart.open_cart_quotation(A), quotation.name)
		self.assertEqual(set(cart.cart_parties(A)), {lead.name, self.customer})

	def test_the_messages_come_in_the_language_of_the_page(self):
		self.make_cart(A)
		frappe.set_user(A)
		previous = frappe.local.lang
		self.addCleanup(setattr, frappe.local, "lang", previous)

		for lang, text in (
			("uk", "Цю адресу не можна використати"),
			("ru", "Этот адрес нельзя использовать"),
			("en", "This address cannot be used"),
		):
			with self.assertRaises(frappe.ValidationError):
				api.save_cart_fields("Bad_Name", "Acme", lang=lang)
			self.assertIn(text, frappe.local.message_log[-1]["message"], lang)


class TestMarkerReset(CartCase):
	"""The marker of a payment for a server of the account ends when the lines of the cart change by another path."""

	MARKER: ClassVar[dict] = {
		cart.SUBDOMAIN: GOOD,
		cart.ORG_NAME: "Acme",
		cart.ADMIN_EMAIL: A,
		cart.ACTION: cart.UPDATE_LICENCE,
		cart.KIND: "seats",
	}

	def setUp(self):
		super().setUp()
		reserve(GOOD, A)  # the name that the cart held

	def marked(self, items=((RENTAL, 2),), **marker):
		"""A cart marked as `save_cart_topup` leaves it: the lines first, then the marker with a database update."""
		doc = self.make_cart(A, items=items)
		frappe.db.set_value("Quotation", doc.name, {**self.MARKER, **marker}, update_modified=False)
		doc.reload()
		return doc

	def change(self, doc, items):
		"""What Webshop's `update_cart` does: the lines of the loaded cart change and the cart is saved. (The type of the
		cart is "Sales" for the save only: Webshop wants a Website Item for a row of a cart, which is not the subject.)"""
		doc.set("items", [])
		for code, qty in items:
			doc.append("items", {"item_code": code, "qty": qty, "rate": 10})
		doc.order_type = "Sales"
		doc.flags.ignore_permissions = True
		user = frappe.session.user
		frappe.set_user("Administrator")  # Webshop saves inside `system_permissions()`
		doc.save()
		frappe.set_user(user)
		frappe.db.set_value("Quotation", doc.name, "order_type", cart.CART_ORDER_TYPE, update_modified=False)
		doc.reload()
		return frappe.db.get_value("Quotation", doc.name, list(self.MARKER), as_dict=True)

	def test_other_lines_of_a_marked_cart_end_the_marker_and_the_name_it_held(self):
		doc = self.marked()

		stored = self.change(doc, ((RENTAL, 2), ("FD-SEAT", 1)))

		self.assertEqual([stored[f] or "" for f in self.MARKER], [""] * len(self.MARKER))

	def test_a_new_quantity_of_the_rental_line_ends_the_marker(self):
		doc = self.marked()

		stored = self.change(doc, ((RENTAL, 5),))

		self.assertEqual([stored[f] or "" for f in self.MARKER], [""] * len(self.MARKER))

	def test_the_name_that_the_cart_held_for_the_account_is_released(self):
		doc = self.marked()

		self.change(doc, ((RENTAL, 5),))

		self.assertLessEqual(frappe.db.get_value("Hosted Domain", GOOD, "expires_at"), now_datetime())

	def test_a_save_with_the_same_lines_keeps_the_marker(self):
		doc = self.marked()

		stored = self.change(doc, ((RENTAL, 2),))

		self.assertEqual(stored[cart.ACTION], cart.UPDATE_LICENCE)
		self.assertEqual(stored[cart.KIND], "seats")

	def test_the_topup_flow_keeps_its_marker_after_the_lines_are_put_and_the_call_is_made_again(self):
		self.turn_on()
		server = frappe._dict(name=GOOD, seats=3, org_name="Acme")
		doc = self.make_cart(
			A, items=((RENTAL, 4),)
		)  # a cart with another quantity: the first call says cart false
		frappe.set_user(A)
		with (
			patch("fossdoc_shop.hosting.api.servers.owned", return_value=server),
			patch("fossdoc_shop.hosting.api.servers.topup_problem", return_value=None),
			patch("fossdoc_shop.hosting.api.servers.kind_problem", return_value=None),
			patch("fossdoc_shop.hosting.api.servers.price", return_value=(10, "USD")),
		):
			self.assertFalse(api.save_cart_topup(GOOD, kind="seats", seats=2)["cart"])
			doc.reload()
			self.change(doc, ((RENTAL, 2),))  # the front end puts the line (update_cart)
			self.assertTrue(api.save_cart_topup(GOOD, kind="seats", seats=2)["cart"])

		row = frappe.db.get_value("Quotation", doc.name, list(self.MARKER), as_dict=True)
		self.assertEqual(
			(row[cart.SUBDOMAIN], row[cart.ACTION], row[cart.KIND]), (GOOD, "update-licence", "seats")
		)

	def test_the_deploy_flow_keeps_its_marker_after_the_lines(self):
		self.turn_on()
		doc = self.make_cart(A, items=((RENTAL, 3),))
		self.change(doc, ((RENTAL, 4),))
		frappe.set_user(A)

		api.save_cart_fields(GOOD, "Acme")

		row = frappe.db.get_value("Quotation", doc.name, [cart.SUBDOMAIN, cart.ACTION], as_dict=True)
		self.assertEqual((row[cart.SUBDOMAIN], row[cart.ACTION]), (GOOD, cart.DEPLOY))

	def test_the_explicit_call_clears_a_marker_that_an_equal_cart_would_keep_and_releases_the_name(self):
		doc = self.marked()  # a new server of the same seats changes no line: the hook cannot see it
		frappe.set_user(A)

		self.assertEqual(api.clear_cart_marker(), {"cleared": True})

		stored = frappe.db.get_value("Quotation", doc.name, list(self.MARKER), as_dict=True)
		self.assertEqual([stored[f] or "" for f in self.MARKER], [""] * len(self.MARKER))
		self.assertEqual(cart.quotation_rental_qty(doc.name), 2)  # the lines stay
		self.assertLessEqual(frappe.db.get_value("Hosted Domain", GOOD, "expires_at"), now_datetime())

	def test_the_explicit_call_does_nothing_without_a_marker_or_without_a_cart(self):
		frappe.set_user(A)
		self.assertEqual(api.clear_cart_marker(), {"cleared": False})  # no cart
		frappe.set_user("Administrator")
		doc = self.make_cart(A)
		frappe.db.set_value("Quotation", doc.name, {cart.ACTION: cart.DEPLOY, cart.SUBDOMAIN: GOOD})
		frappe.set_user(A)

		self.assertEqual(api.clear_cart_marker(), {"cleared": False})

		self.assertEqual(frappe.db.get_value("Quotation", doc.name, cart.ACTION), cart.DEPLOY)

	def test_a_guest_and_another_account_cannot_touch_the_cart_of_somebody_else(self):
		doc = self.marked()
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			api.clear_cart_marker()
		frappe.set_user(B)

		self.assertEqual(api.clear_cart_marker(), {"cleared": False})

		self.assertEqual(frappe.db.get_value("Quotation", doc.name, cart.ACTION), cart.UPDATE_LICENCE)

	def test_the_hook_is_registered_on_the_quotation(self):
		from fossdoc_shop import hooks

		self.assertEqual(
			hooks.doc_events["Quotation"]["validate"], "fossdoc_shop.hosting.cart.reset_topup_marker"
		)


class TestOrderCheck(CartCase):
	"""`check_order` as the hook calls it, on a Sales Order that is only in memory."""

	def setUp(self):
		super().setUp()
		self.turn_on()
		reserve(GOOD, A)
		# Webshop places the order inside system_permissions(): the session user is the Administrator, not the customer
		frappe.set_user("Administrator")

	def refused(self, order):
		with self.assertRaises(frappe.ValidationError):
			cart.check_order(order)

	def test_a_good_order_passes_and_the_organisation_is_normalised(self):
		order = self.good(hosting_org_name="«Ромашка» Мар’яна")

		cart.check_order(order)

		self.assertEqual(order.hosting_org_name, '"Ромашка" Мар\'яна')

	def test_it_only_looks_at_an_order_of_the_cart_with_the_rental_while_the_step_is_on(self):
		bare = {"hosting_subdomain": "", "hosting_org_name": "", "hosting_admin_email": ""}
		# a manual order, an old order, an order of other items and a placed amendment are never touched
		cart.check_order(self.order(order_type="Sales", **bare))
		cart.check_order(self.order(order_type="", **bare))
		cart.check_order(self.order(items=(("FD-SEAT", 2),), **bare))
		cart.check_order(self.order(amended_from="SAL-ORD-0001", **bare))
		frappe.db.set_single_value(SETTINGS, "enabled", 0)  # the step is off: the old behaviour
		cart.check_order(self.order(**bare))
		self.turn_on()
		self.refused(self.order(**bare))

	def test_a_missing_or_bad_name_is_refused(self):
		self.refused(self.order(hosting_org_name="Acme", hosting_admin_email=A))
		for name in ("Bad_Name", "abcd", "www", "a" * 53, "tstcart-acme\n"):
			self.refused(self.good(hosting_subdomain=name))

	def test_a_bad_organisation_or_a_bad_email_is_refused(self):
		for org in ("", "A", "x" * 101, "Acme 😀", "12345"):
			self.refused(self.good(hosting_org_name=org))
		for email in ("", "bad name@example.org", "a@b", "x" * 250 + "@example.org"):
			self.refused(self.good(hosting_admin_email=email))

	def test_the_name_must_be_reserved_for_this_account(self):
		self.refused(self.good(contact_email=B))  # held by A
		self.refused(self.good(hosting_subdomain="tstcart-nothing"))  # no row at all
		for status in ("ordered", "tombstone", "blocked"):
			frappe.db.set_value("Hosted Domain", GOOD, "status", status)
			self.refused(self.good())
		frappe.db.set_value("Hosted Domain", GOOD, "status", "reserved")
		cart.check_order(self.good())

	def test_the_email_must_be_the_one_that_was_frozen_with_the_name(self):
		self.refused(self.good(hosting_admin_email=B))
		self.refused(self.good(hosting_admin_email=A.upper()))

	def test_an_expired_reservation_is_valid_for_its_account_until_somebody_takes_it_over(self):
		frappe.db.set_value("Hosted Domain", GOOD, "expires_at", now_datetime() - timedelta(hours=5))

		cart.check_order(self.good())  # the Pay button has no expiry: nobody took the name

		frappe.db.set_value("Hosted Domain", GOOD, {"account": B, "admin_email": B})  # a take-over
		self.refused(self.good())

	def test_without_the_account_of_the_cart_on_the_order_the_user_of_the_session_is_the_account(self):
		frappe.set_user(B)
		self.refused(self.good(contact_email=""))  # held by A
		frappe.set_user(A)
		cart.check_order(self.good(contact_email=""))
		frappe.set_user("Administrator")
		self.refused(self.good(contact_email=""))  # nobody to hold it for

	def test_stale_fields_on_an_order_without_the_rental_line_are_cleared_whatever_the_order_type(self):
		for order_type in (cart.CART_ORDER_TYPE, "Sales"):
			order = self.good(items=(("FD-SEAT", 2),), order_type=order_type)

			cart.check_order(order)

			self.assertEqual([order.get(f) for f in cart.FIELDS], [None] * len(cart.FIELDS), order_type)

	def test_a_purchase_with_stale_fields_is_not_a_hosted_order_and_keeps_its_letter_and_licence(self):
		from fossdoc_shop import payment

		frappe.db.set_single_value(SETTINGS, "enabled", 0)
		seat = self.order(items=(("FD-SEAT", 2),), order_type="Sales")
		seat.delivery_date = add_days(nowdate(), 7)
		seat.flags.ignore_permissions = True
		seat.flags.ignore_mandatory = True
		seat.insert()
		self.assertFalse(cart.is_hosted_order(seat.name))
		# the stale values come back on the stored order (a cart that had the rental): still not hosted
		frappe.db.set_value("Sales Order", seat.name, cart.SUBDOMAIN, GOOD)
		self.assertFalse(cart.is_hosted_order(seat.name))
		self.assertIsNone(
			payment.payment_order(frappe._dict(reference_doctype="Sales Order", reference_name=seat.name))[
				"hosting_address"
			]
		)
		rental = self.good(order_type="Sales")
		rental.delivery_date = add_days(nowdate(), 7)
		rental.flags.ignore_permissions = True
		rental.flags.ignore_mandatory = True
		rental.insert()
		self.assertTrue(cart.is_hosted_order(rental.name))

	def test_the_check_runs_in_the_hook_of_the_sales_order_before_validation(self):
		hooks = frappe.get_hooks("doc_events")["Sales Order"]["before_validate"]

		self.assertEqual(
			hooks, ["fossdoc_shop.orders.limit_quantities", "fossdoc_shop.hosting.cart.check_order"]
		)

	def test_a_real_order_of_the_cart_is_placed_only_with_a_reserved_name(self):
		from erpnext.selling.doctype.quotation.quotation import _make_sales_order

		frappe.set_user("Administrator")
		quotation = self.make_cart(A)
		frappe.set_user(A)
		api.save_cart_fields("tstcart-real", "Acme")
		frappe.set_user("Administrator")
		self.submit_cart(quotation)
		order = frappe.get_doc(
			_make_sales_order(quotation.name, ignore_permissions=True)
		)  # Webshop maps as system
		order.order_type = cart.CART_ORDER_TYPE
		order.delivery_date = add_days(nowdate(), 7)
		order.flags.ignore_permissions = True
		order.insert()  # as Webshop does: inside system_permissions() the session user is the Administrator  # the hook ran inside, on the values that the mapper copied

		self.assertEqual(order.hosting_subdomain, "tstcart-real")
		frappe.db.set_value(
			"Hosted Domain", "tstcart-real", "account", B
		)  # taken over before the order is placed
		frappe.set_user("Administrator")
		again = frappe.get_doc(_make_sales_order(quotation.name, ignore_permissions=True))
		again.order_type = cart.CART_ORDER_TYPE
		again.delivery_date = add_days(nowdate(), 7)
		again.flags.ignore_permissions = True
		with self.assertRaises(frappe.ValidationError):
			again.insert()


class TestFreeze(CartCase):
	STORED: ClassVar[dict] = {
		cart.SUBDOMAIN: GOOD,
		cart.ORG_NAME: "Acme",
		cart.ADMIN_EMAIL: A,
		cart.STATE: "",
		cart.ACTION: "",
		cart.KIND: "",
	}

	def edited(self, **changes):
		"""The saved order with changes: it has a name and is not new."""
		return self.order(name="SAL-ORD-FREEZE-1", **{**self.STORED, **changes})

	def freeze(self, doc, requests):
		with (
			patch.object(cart, "stored_values", return_value=frappe._dict(self.STORED)),
			patch.object(cart, "has_payment_request", return_value=requests) as asked,
		):
			cart.freeze(doc)
		return asked

	def test_every_hosting_field_is_frozen_once_a_payment_request_exists(self):
		for field, value in (
			(cart.SUBDOMAIN, "tstcart-other"),
			(cart.ORG_NAME, "Other"),
			(cart.ADMIN_EMAIL, B),
			(cart.STATE, "done"),
		):
			with self.assertRaises(frappe.ValidationError, msg=field):
				self.freeze(self.edited(**{field: value}), True)

	def test_the_fields_change_freely_before_a_payment_request(self):
		self.freeze(self.edited(hosting_org_name="Other"), False)

	def test_an_unchanged_save_passes_without_asking_for_the_requests(self):
		asked = self.freeze(self.edited(), True)

		asked.assert_not_called()

	def test_a_new_order_is_not_frozen(self):
		cart.freeze(self.order(**self.STORED))  # no name: it is new

	def test_the_hook_freezes_a_saved_order_of_any_kind(self):
		# not only a cart order: the freeze comes before the narrow check
		doc = self.edited(hosting_org_name="Other")
		doc.order_type = "Sales"
		with (
			patch.object(cart, "stored_values", return_value=frappe._dict(self.STORED)),
			patch.object(cart, "has_payment_request", return_value=True),
			self.assertRaises(frappe.ValidationError),
		):
			cart.check_order(doc)

	def test_the_query_leaves_out_the_cancelled_requests_and_other_orders(self):
		request = frappe.get_doc(
			{
				"doctype": "Payment Request",
				"reference_doctype": "Sales Order",
				"reference_name": "SAL-ORD-FREEZE-2",
				"grand_total": 1,
			}
		)
		request.db_insert()
		self.addCleanup(frappe.db.delete, "Payment Request", {"reference_name": "SAL-ORD-FREEZE-2"})

		self.assertTrue(cart.has_payment_request("SAL-ORD-FREEZE-2"))
		self.assertFalse(cart.has_payment_request("SAL-ORD-FREEZE-3"))
		frappe.db.set_value("Payment Request", request.name, "docstatus", 2)
		self.assertFalse(cart.has_payment_request("SAL-ORD-FREEZE-2"))


class TestStore(CartCase):
	def test_release_ends_only_the_reservation_of_the_account_that_is_not_ordered(self):
		reserve("tstcart-mine", A)
		reserve("tstcart-theirs", B)
		reserve("tstcart-ordered", A, status="ordered")
		now = now_datetime()

		store.release("tstcart-mine", A, now)
		store.release("tstcart-theirs", A, now)
		store.release("tstcart-ordered", A, now)
		store.release("tstcart-missing", A, now)

		def expires(name):
			return frappe.db.get_value("Hosted Domain", name, "expires_at")

		self.assertLessEqual(expires("tstcart-mine"), now)
		self.assertGreater(expires("tstcart-theirs"), now)
		self.assertGreater(expires("tstcart-ordered"), now)
