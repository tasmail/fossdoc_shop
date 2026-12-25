from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from fossdoc_shop import overrides
from fossdoc_shop.payment import SUBJECT_MARK, payment_order
from fossdoc_shop.setup import (
	PAYMENT_NOTIFICATION,
	PAYMENT_PRINT_FORMAT,
	ensure_payment_mail,
	refresh_templates,
)
from fossdoc_shop.tests.seed import seed_settings, use_language

ORDER = {
	"doctype": "Sales Order",
	"name": "SAL-ORD-1",
	"transaction_date": "2026-10-23",
	"currency": "USD",
	"customer_name": "Acme <b>Co</b>",
	"address_display": "1 Main St<br>Kharkiv<br/><script>alert(1)</script>",
	"grand_total": 150,
	"items": [
		{"item_code": "FD-MOD-audit", "item_name": "Audit <i>X</i>", "qty": 1, "rate": 100, "amount": 100},
		{"item_code": "FD-SEAT", "item_name": "Seat", "qty": 5, "rate": 10, "amount": 50},
	],
}


def request(**values):
	return frappe._dict(
		{
			"doctype": "Payment Request",
			"name": "ACC-PRQ-1",
			"reference_doctype": "Sales Order",
			"reference_name": "SAL-ORD-1",
			"email_to": "client@example.org",
			"grand_total": 150,
			"payment_gateway": "Stripe-FossDoc",
			"modified": "2026-10-23 12:00:00",
			**values,
		}
	)


def with_the_order(**extra):
	"""frappe.get_doc that knows the sales order and gives everything else back to Frappe."""
	original = frappe.get_doc

	def get_doc(*args, **kwargs):
		if args and args[0] == "Sales Order":
			return frappe._dict({**ORDER, **extra})
		return original(*args, **kwargs)

	return patch("frappe.get_doc", side_effect=get_doc)


class TestPaymentOrder(FrappeTestCase):
	def test_the_order_of_a_payment_request_is_read_with_its_lines_and_the_address_as_text(self):
		with with_the_order():
			data = payment_order(request())

		self.assertEqual(
			(data["name"], data["total"], data["paid"], data["gateway"]), ("SAL-ORD-1", 150, 150, "Stripe")
		)
		self.assertEqual([row["name"] for row in data["items"]], ["Audit <i>X</i>", "Seat"])
		self.assertEqual(data["address"][:2], ["1 Main St", "Kharkiv"])
		self.assertNotIn("<br", " ".join(data["address"]))

	def test_a_payment_of_anything_else_has_no_order(self):
		self.assertIsNone(payment_order(request(reference_doctype="Sales Invoice")))
		self.assertIsNone(payment_order(request(reference_name=None)))


class TestPaymentMail(FrappeTestCase):
	def setUp(self):
		use_language(self)
		seed_settings()
		frappe.delete_doc("Notification", PAYMENT_NOTIFICATION, force=True)
		ensure_payment_mail()

	def test_the_letter_is_created_once_for_a_payment_request_with_the_pdf_and_a_copy_to_sales(self):
		notification = frappe.get_doc("Notification", PAYMENT_NOTIFICATION)

		self.assertEqual(
			(notification.document_type, notification.event, notification.attach_print),
			("Payment Request", "Custom", 1),
		)
		self.assertEqual(notification.print_format, PAYMENT_PRINT_FORMAT)
		row = notification.recipients[0]
		self.assertEqual((row.receiver_by_document_field, row.cc), ("email_to", "{{ brand().cc }}"))
		self.assertEqual(
			frappe.db.get_value("Print Format", PAYMENT_PRINT_FORMAT, "doc_type"), "Payment Request"
		)

	def test_a_migration_keeps_the_edits_of_a_manager_and_refresh_puts_the_texts_back(self):
		edited = (
			"{# fossdoc_shop fossdoc-licence fossdoc-i18n fossdoc-hosting fossdoc-namelost #}<p>edited</p>"
		)
		frappe.db.set_value("Notification", PAYMENT_NOTIFICATION, "message", edited)

		ensure_payment_mail()
		self.assertEqual(frappe.db.get_value("Notification", PAYMENT_NOTIFICATION, "message"), edited)

		refresh_templates()
		self.assertIn(
			"payment_order(doc)", frappe.db.get_value("Notification", PAYMENT_NOTIFICATION, "message")
		)

	def test_the_letter_shows_the_order_the_lines_the_total_and_a_link_to_the_order_and_escapes_the_text_of_a_customer(
		self,
	):
		message = frappe.db.get_value("Notification", PAYMENT_NOTIFICATION, "message")

		with with_the_order():
			html = frappe.render_template(message, {"doc": request()})

		self.assertIn("SAL-ORD-1", html)
		self.assertIn("USD 150.00", html)
		self.assertIn("5 × 10.00", html)
		self.assertIn('href="https://shop.test.example/orders/SAL-ORD-1"', html)
		self.assertIn("Acme &lt;b&gt;Co&lt;/b&gt;", html)
		self.assertNotIn("<script>", html)
		self.assertNotIn("Audit <i>X</i>", html)

	def test_the_letter_of_a_rented_server_says_it_is_being_prepared_in_each_language_and_gives_no_licence_text(
		self,
	):
		message = frappe.db.get_value("Notification", PAYMENT_NOTIFICATION, "message")
		expected = {
			"uk": (
				"Оплату отримано. Ваш сервер створюється; FossDoc надішле вам лист, коли він буде готовий.",
				"Адреса вашого сервера:",
			),
			"ru": (
				"Оплата получена. Ваш сервер создаётся; FossDoc отправит вам письмо, когда он будет готов.",
				"Адрес вашего сервера:",
			),
			"en": (
				"Payment received. Your server is being created; FossDoc will e-mail you when it is ready.",
				"The address of your server:",
			),
		}
		for lang, (prepared, address) in expected.items():
			use_language(self, lang)
			with with_the_order(
				hosting_subdomain="acmecorp",
				items=[
					{"item_code": "FD-RENT-SEAT", "item_name": "Rental", "qty": 3, "rate": 10, "amount": 30}
				],
			):
				html = frappe.render_template(message, {"doc": request()})
			self.assertIn(prepared, html, lang)
			self.assertIn(address, html, lang)
			self.assertIn("https://acmecorp.fossdoc.com", html, lang)
			# no "the licence will be prepared by a manager", no installers, no instruction for a local install
			for gone in ("менеджер", "manager", "менеджер", "howtoinstall", "License.xml"):
				self.assertNotIn(gone, html, (lang, gone))
			self.assertIn("SAL-ORD-1", html)  # the rest of the letter stays

	def test_the_letter_of_an_order_without_a_server_keeps_its_text(self):
		message = frappe.db.get_value("Notification", PAYMENT_NOTIFICATION, "message")

		with with_the_order():
			html = frappe.render_template(message, {"doc": request()})

		self.assertIn("Ліцензію для вашого замовлення підготує менеджер", html)
		self.assertNotIn("fossdoc.com", html)
		self.assertNotIn("Ваш сервер готується", html)

	def test_a_letter_made_before_the_servers_is_replaced_once_by_the_migration(self):
		old = "{# fossdoc_shop fossdoc-licence fossdoc-i18n #}<p>old</p>"
		frappe.db.set_value("Notification", PAYMENT_NOTIFICATION, "message", old)

		ensure_payment_mail()

		self.assertIn("fossdoc-hosting", frappe.db.get_value("Notification", PAYMENT_NOTIFICATION, "message"))

	def test_the_letter_and_the_pdf_follow_the_language_of_the_order(self):
		message = frappe.db.get_value("Notification", PAYMENT_NOTIFICATION, "message")
		doc = frappe.get_doc(
			{
				"doctype": "Payment Request",
				"name": "ACC-PRQ-1",
				**{k: v for k, v in request().items() if k not in ("doctype", "name")},
			}
		)
		doc.name = "ACC-PRQ-1"
		expected = {
			"ru": ("Спасибо за оплату", "Подтверждение оплаты"),
			"en": ("Thank you for your payment", "Payment confirmation"),
		}
		for lang, (thanks, receipt) in expected.items():
			use_language(self, lang)
			with with_the_order():
				html = frappe.render_template(message, {"doc": request()})
				pdf_html = frappe.get_print(
					"Payment Request", doc=doc, print_format=PAYMENT_PRINT_FORMAT, as_pdf=False
				)
			self.assertIn(thanks, html, lang)
			self.assertNotIn("Дякуємо", html, lang)
			self.assertIn(f"<h1>{receipt}</h1>", pdf_html, lang)

	def test_the_pdf_is_a_confirmation_with_the_payer_the_lines_and_the_stamp(self):
		doc = frappe.get_doc(
			{
				"doctype": "Payment Request",
				"name": "ACC-PRQ-1",
				**{k: v for k, v in request().items() if k not in ("doctype", "name")},
			}
		)
		doc.name = "ACC-PRQ-1"

		with with_the_order():
			html = frappe.get_print(
				"Payment Request", doc=doc, print_format=PAYMENT_PRINT_FORMAT, as_pdf=False
			)
			pdf = frappe.get_print("Payment Request", doc=doc, print_format=PAYMENT_PRINT_FORMAT, as_pdf=True)

		for part in (
			"Підтвердження оплати",
			"СПЛАЧЕНО",
			"SAL-ORD-1",
			"Kharkiv",
			"Test Seller Co",
			"sales@test.example",
		):
			self.assertIn(part, html)
		self.assertNotIn("<script>alert", html)
		self.assertTrue(pdf.startswith(b"%PDF"))


class TestSendPaymentLetter(FrappeTestCase):
	def setUp(self):
		use_language(self)

	def test_the_letter_is_sent_for_an_order_with_an_address_of_the_payer(self):
		with (
			patch("frappe.get_doc") as get_doc,
			patch("frappe.sendmail") as sendmail,
			patch("frappe.attach_print", return_value={"fname": "x.pdf", "fcontent": b""}),
			patch("frappe.render_template", return_value="letter"),
		):
			overrides.send_payment_letter(request())

		get_doc.assert_called_once_with("Notification", PAYMENT_NOTIFICATION)
		sendmail.assert_called_once()

	def send_with_a_licence(self, hosted):
		with (
			patch("frappe.get_doc"),
			patch("frappe.sendmail") as sendmail,
			patch("frappe.attach_print", return_value={"fname": "x.pdf", "fcontent": b""}),
			patch("frappe.render_template", return_value="letter"),
			patch("fossdoc_shop.licensing.issued_file", return_value="FILE-1"),
			patch("fossdoc_shop.licensing.file_bytes", return_value=b"<xml/>"),
			patch("fossdoc_shop.hosting.cart.is_hosted_order", return_value=hosted),
		):
			overrides.send_payment_letter(request())
		return [a["fname"] for a in sendmail.call_args.kwargs["attachments"]]

	def test_the_licence_goes_to_the_customer_only_for_an_order_without_a_server(self):
		self.assertEqual(self.send_with_a_licence(hosted=False), ["x.pdf", "License.xml"])
		self.assertEqual(self.send_with_a_licence(hosted=True), ["x.pdf"])  # it goes to the server

	def test_an_order_is_hosted_when_it_holds_a_server_address(self):
		from fossdoc_shop.hosting import cart

		self.assertFalse(cart.is_hosted_order("SAL-ORD-NONE"))
		with patch.object(frappe.db, "get_value", return_value="acmecorp"):
			self.assertTrue(cart.is_hosted_order("SAL-ORD-1"))

	def test_nothing_is_sent_for_another_document_or_without_an_address(self):
		with patch("frappe.get_doc") as get_doc:
			overrides.send_payment_letter(request(reference_doctype="Sales Invoice"))
			overrides.send_payment_letter(request(email_to=None))

		get_doc.assert_not_called()

	def test_a_failure_of_the_letter_is_logged_and_never_undoes_the_payment(self):
		with (
			patch("frappe.get_doc"),
			patch("frappe.sendmail", side_effect=RuntimeError("smtp down")),
			patch("frappe.attach_print", return_value={"fname": "x.pdf", "fcontent": b""}),
			patch("frappe.render_template", return_value="letter"),
			patch("frappe.log_error") as log,
		):
			overrides.send_payment_letter(request())

		log.assert_called_once()

	def test_the_payment_request_of_the_shop_sends_the_letter_after_it_books_the_payment(self):
		order = []
		paid = overrides.PaymentRequest.__new__(overrides.PaymentRequest)
		with (
			patch.object(
				overrides.PaymentRequest.__mro__[1],
				"set_as_paid",
				lambda self: order.append("booked") or "pe",
			),
			patch("fossdoc_shop.overrides.send_payment_letter", lambda req: order.append("letter")),
		):
			result = paid.set_as_paid()

		self.assertEqual((result, order), ("pe", ["booked", "letter"]))

	def test_the_reply_to_of_the_letter_is_sales(self):
		seed_settings()
		doc = frappe._dict(
			reference_doctype="Payment Request",  # the reference of a payment letter (the first test used Communication)
			message=f"From: a@example.org\nTo: b@example.org\nSubject: {SUBJECT_MARK} SAL-1 отримано\nReply-To: noreply@example.org\n\nbody\n",
		)

		overrides.set_reply_to(doc)

		self.assertIn("sales@test.example", doc.message)

	def test_the_subject_names_the_order(self):
		subject = frappe.db.get_value("Notification", PAYMENT_NOTIFICATION, "subject")

		self.assertEqual(
			frappe.render_template(subject, {"doc": request()}), f"{SUBJECT_MARK} SAL-ORD-1 отримано"
		)
