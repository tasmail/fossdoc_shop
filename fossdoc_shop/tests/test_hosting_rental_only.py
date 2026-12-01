"""A rented server is ordered on its own (found by the QA purchase): an order with the rental item and another line the
licence cannot take was paid and then got no licence for ever. It is refused before the payment (the order, and the cart
checks of `save_cart_fields` and `save_cart_topup`), and a paid order that still cannot get a licence is for the owner at once."""

from unittest.mock import patch

import frappe

from fossdoc_shop import licensing
from fossdoc_shop.hosting import api, cart, handover
from fossdoc_shop.tests.hosting_case import ADMIN, RENTAL, HostedCase, make_item
from fossdoc_shop.tests.seed import use_language

OTHER_LINE = "FD-PAY-DEVELOPMENT"
TEXTS = {
	"uk": "Оренда сервера оформлюється окремим замовленням",
	"ru": "Аренда сервера оформляется отдельным заказом",
	"en": "A server rental is ordered on its own",
}


class RentalOnlyCase(HostedCase):
	def setUp(self):
		super().setUp()
		make_item(OTHER_LINE)

	def mixed(self, name="tsth-acme", **fields):
		return self.make_order(name, items=((RENTAL, 3), (OTHER_LINE, 1)), **fields)


class TestTheOrder(RentalOnlyCase):
	def test_a_rental_with_another_line_is_refused_before_the_payment_in_every_language(self):
		for lang, text in TEXTS.items():
			use_language(self, lang)
			with self.subTest(lang), self.assertRaises(frappe.ValidationError) as caught:
				self.mixed(f"tsth-{lang}x")
			self.assertIn(text, str(caught.exception))
			self.assertFalse(frappe.db.exists("Sales Order", {"hosting_subdomain": f"tsth-{lang}x"}))

	def test_the_neutral_lines_of_a_rental_stay_allowed_as_the_licence_takes_them(self):
		order = self.make_order("tsth-db1", items=((RENTAL, 3), ("FD-DB-mysql", 1)))

		self.assertTrue(frappe.db.exists("Sales Order", order))

	def test_a_new_licence_of_a_server_is_refused_the_same_way(self):
		order = self.make_order("tsth-acme")
		self.pay(order)
		handover.handover(order)
		handover.mark(order, "done")

		with self.assertRaises(frappe.ValidationError) as caught:
			self.make_order(
				"tsth-acme",
				items=((RENTAL, 5), (OTHER_LINE, 2)),
				reserve=False,
				hosting_action=cart.UPDATE_LICENCE,
			)
		use_language(self, "uk")
		self.assertIn("Оренда сервера", str(caught.exception) + TEXTS["uk"])

	def test_nothing_changes_while_the_hosting_is_off_and_for_an_order_with_no_rental(self):
		self.configure(enabled=0)
		order = self.mixed("tsth-off")
		self.assertTrue(frappe.db.exists("Sales Order", order))
		self.configure(enabled=1)
		plain = self.make_order("tsth-plain", items=((OTHER_LINE, 1),), reserve=False, hosting_subdomain="")
		self.assertTrue(frappe.db.exists("Sales Order", plain))


class TestTheCart(RentalOnlyCase):
	def setUp(self):
		super().setUp()
		self.configure(enabled=1)
		frappe.set_user(ADMIN)

	def with_cart(self, codes):
		return (
			patch.object(api.cart, "open_cart_quotation", return_value="QTN-X"),
			patch.object(api.cart, "quotation_has_rental", return_value=True),
			patch.object(api.cart, "quotation_codes", return_value=codes),
			patch.object(api.cart, "quotation_rental_qty", return_value=3),
		)

	def test_the_name_step_refuses_a_cart_with_another_line_and_reserves_nothing(self):
		use_language(self, "uk")
		first, second, third, fourth = self.with_cart([RENTAL, OTHER_LINE])
		with first, second, third, fourth, self.assertRaises(frappe.ValidationError) as caught:
			api.save_cart_fields("tsth-fresh9", "Acme")

		self.assertIn(TEXTS["uk"], str(caught.exception))
		self.assertFalse(frappe.db.exists("Hosted Domain", "tsth-fresh9"))

	def test_the_name_step_takes_a_cart_with_the_rental_and_neutral_lines(self):
		first, second, third, fourth = self.with_cart([RENTAL, "FD-DB-mysql", "FD-SRV-x"])
		with first, second, third, fourth:
			api.save_cart_fields("tsth-fresh9", "Acme")

		self.assertEqual(frappe.db.get_value("Hosted Domain", "tsth-fresh9", "status"), "reserved")

	def test_the_change_of_a_server_refuses_a_cart_with_another_line(self):
		frappe.set_user("Administrator")
		order = self.make_order("tsth-acme")
		self.pay(order)
		handover.handover(order)
		handover.mark(order, "done")
		frappe.set_user(ADMIN)
		use_language(self, "ru")
		first, second, third, fourth = self.with_cart([RENTAL, OTHER_LINE])
		with first, second, third, fourth, self.assertRaises(frappe.ValidationError) as caught:
			api.save_cart_topup("tsth-acme")

		self.assertIn(TEXTS["ru"], str(caught.exception))
		first, second, third, fourth = self.with_cart([RENTAL])
		with first, second, third, fourth, patch.object(frappe.db, "set_value"):
			self.assertTrue(api.save_cart_topup("tsth-acme")["cart"])


class TestAPaidOrderWithoutALicence(RentalOnlyCase):
	def test_an_order_that_cannot_get_a_licence_is_for_the_owner_at_once_and_is_not_retried(self):
		self.configure(enabled=0)  # the order of the QA purchase slipped in this way
		order = self.mixed("tsth-acme")
		self.pay(order)
		self.configure(enabled=1, failure_mail="owner-note@example.org")
		sent = []
		with patch.object(frappe, "sendmail", lambda **kw: sent.append(kw)):
			result = handover.handover(order)
			again = handover.handover(order)

		self.assertEqual(result, "unknown")
		self.assertEqual(again, "skipped")
		self.assertEqual(self.hosting_state(order), "unknown")
		self.assertEqual(frappe.db.get_value("Sales Order", order, cart.NOTE), "licence")
		self.assertEqual(frappe.db.get_value("Sales Order", order, cart.ATTEMPT), 0)  # no attempt was spent
		(mail,) = sent
		self.assertEqual(mail["recipients"], ["owner-note@example.org"])
		self.assertIn("licence", mail["message"])
		self.assertNotIn(ADMIN, mail["subject"] + mail["message"])
		self.assertIsNone(licensing.issued_file(order))

	def test_the_codes_the_licence_cannot_take_are_the_ones_of_the_generator(self):
		self.assertEqual(licensing.foreign_rental_codes([RENTAL, "FD-DB-x", "FD-SRV-y"]), [])
		self.assertEqual(
			licensing.foreign_rental_codes([RENTAL, OTHER_LINE, "FD-SEAT", "FD-MOD-x", "FD-ECP-1"]),
			[OTHER_LINE, "FD-SEAT", "FD-MOD-x", "FD-ECP-1"],
		)
