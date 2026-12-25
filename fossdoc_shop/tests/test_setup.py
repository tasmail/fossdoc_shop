import json

import frappe
from frappe.tests.utils import FrappeTestCase

from fossdoc_shop.calculation import MARKER
from fossdoc_shop.setup import (
	AGREEMENT,
	LATEFEE_MARK,
	LETTER_HEAD,
	NOTIFICATION,
	PAYMENT_NOTIFICATION,
	PRINT_FORMAT,
	SIGNATURE,
	add_agreement_paragraph,
	ensure_calculation_mail,
	ensure_late_fee_item,
	ensure_letter_head,
	ensure_payment_mail,
	ensure_reminder_mails,
	read,
	refresh_templates,
)
from fossdoc_shop.tests.seed import seed_settings, use_language


def communication(content):
	return frappe.get_doc({"doctype": "Communication", "content": content, "sender": "client@example.com"})


class TestCalculationMail(FrappeTestCase):
	def setUp(self):
		use_language(self)
		seed_settings()
		ensure_calculation_mail()

	def test_the_notification_is_created_once_and_a_migration_keeps_the_edits_of_a_manager(self):
		edited = "{# fossdoc_shop fossdoc-i18n fossdoc-topup #}<p>edited by a manager</p>"
		frappe.db.set_value("Notification", NOTIFICATION, "message", edited)

		ensure_calculation_mail()
		ensure_calculation_mail()

		self.assertEqual(frappe.db.count("Notification", {"name": NOTIFICATION}), 1)
		self.assertEqual(frappe.db.get_value("Notification", NOTIFICATION, "message"), edited)

	def test_an_old_letter_without_the_mark_of_the_app_is_replaced_once(self):
		frappe.db.set_value("Notification", NOTIFICATION, "message", "<p>made by the scripts of the site</p>")

		ensure_calculation_mail()

		self.assertIn("fossdoc_shop", frappe.db.get_value("Notification", NOTIFICATION, "message"))

	def test_a_letter_made_before_the_extra_seats_is_replaced_once_so_a_quote_of_them_is_read(self):
		old = "{# fossdoc_shop fossdoc-i18n #}<p>the letter before the extra seats</p>"
		frappe.db.set_value("Notification", NOTIFICATION, "message", old)

		ensure_calculation_mail()

		message = frappe.db.get_value("Notification", NOTIFICATION, "message")
		self.assertIn("fossdoc-topup", message)
		self.assertIn("calc.kind == 'topup'", message)

	def test_the_texts_of_the_app_are_put_back_only_on_purpose(self):
		frappe.db.set_value("Notification", NOTIFICATION, "message", "edited by a manager")
		frappe.db.set_value("Print Format", PRINT_FORMAT, "html", "edited")

		refresh_templates()

		self.assertIn("parse_calculation", frappe.db.get_value("Notification", NOTIFICATION, "message"))
		self.assertIn("Комерційна пропозиція", frappe.db.get_value("Print Format", PRINT_FORMAT, "html"))

	def test_the_offer_has_a_letter_head_that_is_default_only_when_the_site_has_none(self):
		self.assertTrue(frappe.db.exists("Letter Head", LETTER_HEAD))
		self.assertEqual(frappe.db.count("Letter Head", {"is_default": 1}), 1)

	def test_a_new_letter_head_takes_the_default_from_a_stock_one_of_erpnext_and_from_no_other(self):
		def default_after(current):
			frappe.delete_doc("Letter Head", LETTER_HEAD, force=True)
			frappe.db.delete("Letter Head", {"name": ["in", ["Company Letterhead - Grey", "Chosen"]]})
			frappe.db.set_value("Letter Head", {"is_default": 1}, "is_default", 0)
			if current:
				frappe.get_doc(
					{
						"doctype": "Letter Head",
						"letter_head_name": current,
						"source": "HTML",
						"content": "x",
						"is_default": 1,
					}
				).insert(ignore_permissions=True)
			ensure_letter_head()
			return frappe.db.get_value("Letter Head", {"is_default": 1}, "name")

		self.assertEqual(
			default_after("Company Letterhead - Grey"), LETTER_HEAD
		)  # ERPNext 16 makes it at install
		self.assertEqual(default_after("Chosen"), "Chosen")
		self.assertEqual(default_after(None), LETTER_HEAD)  # a site with no default

	def test_the_notification_mails_the_sender_of_a_calculation_only(self):
		doc = frappe.get_doc("Notification", NOTIFICATION)

		self.assertEqual(doc.document_type, "Communication")
		self.assertEqual(doc.event, "New")
		self.assertEqual(doc.recipients[0].receiver_by_document_field, "sender")
		self.assertTrue(frappe.safe_eval(doc.condition, None, {"doc": communication(MARKER + "\n{}")}))
		self.assertFalse(frappe.safe_eval(doc.condition, None, {"doc": communication("Hello")}))

	def test_the_letter_shows_the_lines_and_the_total(self):
		body = json.dumps(
			{
				"lang": "uk",
				"perMonth": True,
				"total": 450,
				"lines": [{"code": "seat", "name": "Клієнтських місць", "qty": 9, "unit": 50, "total": 450}],
			},
			ensure_ascii=False,
		)
		message = frappe.db.get_value("Notification", NOTIFICATION, "message")

		html = frappe.render_template(message, {"doc": communication(f"{MARKER}\n{body}")})

		self.assertIn("Клієнтських місць", html)
		self.assertIn("9 × 50\u00a0грн", html)
		self.assertIn("450\u00a0грн", html)
		self.assertIn("щомісяця", html)

	def test_a_message_that_is_not_a_calculation_gets_a_plain_answer_and_no_html_from_the_guest(self):
		message = frappe.db.get_value("Notification", NOTIFICATION, "message")
		content = MARKER + "\n" + json.dumps({"lines": [{"code": "x", "name": "<script>alert(1)</script>"}]})

		html = frappe.render_template(message, {"doc": communication(content)})

		self.assertNotIn("<script>", html)


class TestOffer(FrappeTestCase):
	def setUp(self):
		use_language(self)
		seed_settings()
		ensure_calculation_mail()
		self.content = (
			MARKER
			+ "\n"
			+ json.dumps(
				{
					"lang": "uk",
					"total": 150,
					"lines": [
						{
							"code": "no-such-item",
							"name": "Модуль <b>X</b>",
							"qty": 1,
							"unit": 100,
							"total": 100,
						},
						{"code": "seat", "name": "Місця", "qty": 5, "unit": 10, "total": 50},
					],
				},
				ensure_ascii=False,
			)
		)

	def test_the_notification_attaches_the_offer(self):
		doc = frappe.get_doc("Notification", NOTIFICATION)

		self.assertEqual((doc.attach_print, doc.print_format), (1, PRINT_FORMAT))

	def test_the_offer_lists_the_lines_the_total_and_the_requisites_and_escapes_the_text_of_a_guest(self):
		html = frappe.render_template(
			frappe.db.get_value("Print Format", PRINT_FORMAT, "html"),
			{"doc": communication(self.content)},
		)

		self.assertIn("Комерційна пропозиція", html)
		self.assertIn("150\u00a0грн", html)
		self.assertIn("5", html)
		self.assertNotIn("<b>X</b>", html)

	def test_the_offer_is_rendered_as_a_pdf(self):
		doc = communication(self.content)
		doc.name = "TEST-OFFER"

		pdf = frappe.get_print("Communication", doc=doc, print_format=PRINT_FORMAT, as_pdf=True)

		self.assertTrue(pdf.startswith(b"%PDF"))


class TestOneSourceOfLook(FrappeTestCase):
	def test_the_code_and_the_templates_hold_no_business_data_of_the_seller(self):
		import re
		from pathlib import Path

		root = Path(__file__).resolve().parent.parent
		files = [
			p for p in root.rglob("*") if p.suffix in {".py", ".html", ".css"} and "tests" not in p.parts
		]
		patterns = {
			"an e-mail address": r"[\w.+-]+@[\w-]+\.[a-z]{2,}",
			"a phone number": r"\+\d[\d ()-]{7,}",
			"a colour": r"#[0-9a-fA-F]{6}\b",
			# the namespaces of XML are names of a format; the National Bank and the check of Google are public services: not the seller
			"a site address": r"https?://(?!www\.w3\.org|www\.foss\.kharkov\.ua/FossDoc/|bank\.gov\.ua/|www\.google\.com/recaptcha/|api\.github\.com|github\.com/)[\w.-]+\.[a-z]{2,}",
		}
		for path in files:
			if path.name in {"hooks.py"}:  # the publisher and the e-mail of the app itself
				continue
			text = path.read_text(encoding="utf-8")
			for what, pattern in patterns.items():
				self.assertIsNone(re.search(pattern, text), f"{path.name} hardcodes {what}")

	def test_the_button_of_the_letter_leads_to_the_cart_for_a_cart_and_to_the_calculator_for_a_calculation(
		self,
	):
		seed_settings()
		ensure_calculation_mail()
		message = frappe.db.get_value("Notification", NOTIFICATION, "message")
		for kind, url in (
			("cart", "https://shop.test.example/basket"),
			("calculator", "https://shop.test.example/calc"),
		):
			body = {"kind": kind, "lines": [{"code": "a", "name": "A", "qty": 1, "unit": 1, "total": 1}]}
			doc = communication(MARKER + "\n" + json.dumps(body))

			html = frappe.render_template(message, {"doc": doc})

			self.assertIn(f'href="{url}"', html, kind)

	def test_a_quote_of_extra_seats_names_the_licence_offers_no_order_and_leaves_out_the_features(self):
		use_language(self)
		seed_settings()
		ensure_calculation_mail(overwrite=True)
		body = {
			"kind": "topup",
			"licensee": "ТОВ <b>Ромашка</b>",
			"total": 518.1,
			"lines": [
				{"code": "FD-SEAT", "name": "Докупівля місць", "qty": 10, "unit": 51.81, "total": 518.1}
			],
		}
		doc = communication(MARKER + "\n" + json.dumps(body, ensure_ascii=False))

		letter = frappe.render_template(
			frappe.db.get_value("Notification", NOTIFICATION, "message"), {"doc": doc}
		)
		offer = frappe.render_template(
			frappe.db.get_value("Print Format", PRINT_FORMAT, "html"), {"doc": doc}
		)

		self.assertIn("докупівлі робочих місць", letter)
		self.assertIn("ТОВ &lt;b&gt;Ромашка&lt;/b&gt;", letter)
		self.assertNotIn("Продовжити оформлення", letter)  # nothing to order: the manager sends the invoice
		self.assertIn("518.10\u00a0грн", offer)
		self.assertIn("Ліцензіат:", offer)
		self.assertNotIn("Можливості системи", offer)
		self.assertNotIn("<b>Ромашка</b>", offer)

	def test_the_offer_and_the_letter_use_the_settings(self):
		seed_settings()
		ensure_calculation_mail()
		body = (
			MARKER
			+ "\n"
			+ json.dumps({"lines": [{"code": "a", "name": "A", "qty": 1, "unit": 1, "total": 1}]})
		)
		doc = communication(body)
		doc.name = "TEST-LOOK"

		html = frappe.get_print("Communication", doc=doc, print_format=PRINT_FORMAT, as_pdf=False)
		letter = frappe.render_template(
			frappe.db.get_value("Notification", NOTIFICATION, "message"), {"doc": doc}
		)

		self.assertIn("Test Seller Co", html)
		self.assertIn("sales@test.example", html)
		self.assertIn("#112233", html)
		self.assertIn("https://shop.test.example/calc", letter)
		self.assertIn("Test Legal LLC", letter)
		self.assertIn("TestDoc", letter)


class TestPaymentRemindersSetup(FrappeTestCase):
	"""The agreement paragraph of the payment letter, the item of the fee and the two letters of the reminders."""

	def setUp(self):
		use_language(self)
		seed_settings()
		ensure_payment_mail()
		self.switch = frappe.db.get_single_value("Hosting Settings", "payment_reminders_enabled")
		frappe.db.set_single_value("Hosting Settings", "payment_reminders_enabled", 1)
		frappe.clear_cache(doctype="Hosting Settings")
		# the letter as it was before the paragraph: the old shipped text
		self.old = read("payment_mail.html").replace(AGREEMENT, "")
		frappe.db.set_value("Notification", PAYMENT_NOTIFICATION, "message", self.old)
		frappe.db.delete(
			"Comment", {"reference_doctype": "Notification", "reference_name": PAYMENT_NOTIFICATION}
		)

	def tearDown(self):
		frappe.db.rollback()
		frappe.db.set_single_value("Hosting Settings", "payment_reminders_enabled", self.switch or 0)
		frappe.clear_cache(doctype="Hosting Settings")

	def message(self):
		return frappe.db.get_value("Notification", PAYMENT_NOTIFICATION, "message")

	def test_the_paragraph_is_added_once_before_the_signature_and_the_old_text_is_kept_in_a_comment(self):
		add_agreement_paragraph()
		add_agreement_paragraph()

		message = self.message()
		self.assertEqual(message.count(LATEFEE_MARK), 1)
		self.assertIn(AGREEMENT + SIGNATURE, message)
		self.assertEqual(message.replace(AGREEMENT, ""), self.old)
		(comment,) = frappe.get_all(
			"Comment",
			filters={"reference_doctype": "Notification", "reference_name": PAYMENT_NOTIFICATION},
			pluck="content",
		)
		self.assertIn("before the signature", comment)
		self.assertIn("З повагою", comment)
		rendered = frappe.render_template(message, {"doc": frappe._dict(reference_doctype="Payment Request")})
		self.assertIn("https://shop.test.example/terms", rendered)
		self.assertIn("автоматично погоджується", rendered)

	def test_the_shipped_template_never_carries_the_paragraph_so_only_the_switch_puts_it_in(self):
		self.assertNotIn(LATEFEE_MARK, read("payment_mail.html"))
		frappe.db.set_single_value("Hosting Settings", "payment_reminders_enabled", 0)
		frappe.clear_cache(doctype="Hosting Settings")

		refresh_templates()  # the texts of the app, the switch is off
		ensure_payment_mail(overwrite=True)

		self.assertNotIn(LATEFEE_MARK, self.message())
		self.assertEqual(self.message(), read("payment_mail.html"))

	def test_putting_the_texts_back_keeps_the_paragraph_once_and_leaves_the_two_reminder_letters_alone(self):
		from fossdoc_shop.hosting.reminders import FINAL_NOTIFICATION

		ensure_reminder_mails()
		add_agreement_paragraph()
		frappe.db.set_value("Notification", FINAL_NOTIFICATION, "message", "edited by a manager")

		refresh_templates()
		refresh_templates()

		self.assertEqual(self.message().count(LATEFEE_MARK), 1)
		self.assertIn(AGREEMENT + SIGNATURE, self.message())
		self.assertEqual(
			frappe.db.get_value("Notification", FINAL_NOTIFICATION, "message"), "edited by a manager"
		)

	def test_the_link_of_the_paragraph_goes_to_the_terms_page_of_the_language_of_the_letter(self):
		from fossdoc_shop.branding import terms_url

		add_agreement_paragraph()
		for lang, path in (("uk", "/terms"), ("ru", "/ru/terms"), ("en", "/en/terms")):
			with self.subTest(lang=lang):
				use_language(self, lang)
				self.assertEqual(terms_url(), "https://shop.test.example" + path)
				rendered = frappe.render_template(
					self.message(), {"doc": frappe._dict(reference_doctype="Payment Request")}
				)
				self.assertIn(f'href="https://shop.test.example{path}"', rendered)

	def test_nothing_is_added_while_the_reminders_are_off(self):
		frappe.db.set_single_value("Hosting Settings", "payment_reminders_enabled", 0)
		frappe.clear_cache(doctype="Hosting Settings")

		add_agreement_paragraph()

		self.assertEqual(self.message(), self.old)

	def test_the_switch_putting_the_reminders_on_adds_it(self):
		frappe.db.set_single_value("Hosting Settings", "payment_reminders_enabled", 0)
		frappe.clear_cache(doctype="Hosting Settings")
		settings = frappe.get_doc("Hosting Settings")
		settings.payment_reminders_enabled = 1
		settings.save()

		self.assertIn(LATEFEE_MARK, self.message())

	def test_what_the_managers_made_stays_the_letter_head_the_print_format_and_a_disabled_letter(self):
		frappe.db.set_value("Letter Head", LETTER_HEAD, "content", "<b>edited head</b>")
		frappe.db.set_value("Print Format", "Підтвердження оплати FossDoc", "html", "edited receipt")
		frappe.db.set_value("Notification", PAYMENT_NOTIFICATION, {"enabled": 0, "attach_print": 0})

		add_agreement_paragraph()

		self.assertEqual(frappe.db.get_value("Letter Head", LETTER_HEAD, "content"), "<b>edited head</b>")
		self.assertEqual(
			frappe.db.get_value("Print Format", "Підтвердження оплати FossDoc", "html"), "edited receipt"
		)
		self.assertEqual(
			frappe.db.get_value("Notification", PAYMENT_NOTIFICATION, ["enabled", "attach_print"]), (0, 0)
		)
		self.assertIn(LATEFEE_MARK, self.message())

	def test_a_letter_that_a_manager_rewrote_gets_the_paragraph_before_its_last_closing_tag(self):
		frappe.db.set_value("Notification", PAYMENT_NOTIFICATION, "message", "<div><p>my words</p></div>")

		add_agreement_paragraph()

		self.assertEqual(self.message(), "<div><p>my words</p>" + AGREEMENT + "</div>")
		comment = frappe.db.get_value(
			"Comment",
			{"reference_name": PAYMENT_NOTIFICATION, "reference_doctype": "Notification"},
			"content",
		)
		self.assertIn("the signature was not found", comment)
		self.assertIn("my words", comment)

	def test_the_marker_is_not_one_of_the_marks_that_replace_the_whole_letter(self):
		frappe.db.set_value(
			"Notification", PAYMENT_NOTIFICATION, "message", self.old.replace("fossdoc-hosting", "x")
		)
		ensure_payment_mail()  # the old marks decide: this one is replaced (the old behaviour)
		self.assertIn("fossdoc-hosting", self.message())
		self.assertNotIn(
			LATEFEE_MARK,
			frappe.db.get_value("Notification", PAYMENT_NOTIFICATION, "message").replace(AGREEMENT, ""),
		)

	def test_the_item_of_the_fee_is_a_service_made_once(self):
		frappe.db.delete("Item", {"item_code": "FD-SRV-LATEFEE"})

		ensure_late_fee_item()
		ensure_late_fee_item()

		item = frappe.db.get_value(
			"Item", "FD-SRV-LATEFEE", ["item_name", "is_stock_item", "is_sales_item"], as_dict=True
		)
		self.assertEqual(
			(item.item_name, item.is_stock_item, item.is_sales_item), ("Надбавка за прострочену оплату", 0, 1)
		)
		self.assertFalse(frappe.db.exists("Item Price", {"item_code": "FD-SRV-LATEFEE"}))
		self.assertFalse(frappe.db.exists("Website Item", {"item_code": "FD-SRV-LATEFEE"}))

	def test_the_two_letters_are_made_once_and_the_edits_of_a_manager_stay(self):
		from fossdoc_shop.hosting.reminders import FINAL_NOTIFICATION, REMINDER_NOTIFICATION

		ensure_reminder_mails()
		frappe.db.set_value("Notification", FINAL_NOTIFICATION, "message", "edited by a manager")

		ensure_reminder_mails()

		self.assertEqual(
			frappe.db.get_value("Notification", FINAL_NOTIFICATION, "message"), "edited by a manager"
		)
		for name in (REMINDER_NOTIFICATION, FINAL_NOTIFICATION):
			row = frappe.db.get_value(
				"Notification", name, ["document_type", "event", "enabled"], as_dict=True
			)
			self.assertEqual((row.document_type, row.event, row.enabled), ("Sales Order", "Custom", 1))
			self.assertFalse(frappe.get_all("Notification Recipient", filters={"parent": name}))
		refresh_templates()  # the managers' texts of these two letters are not touched
		self.assertEqual(
			frappe.db.get_value("Notification", FINAL_NOTIFICATION, "message"), "edited by a manager"
		)
		ensure_reminder_mails(overwrite=True)  # only on purpose
		self.assertIn("fossdoc_shop", frappe.db.get_value("Notification", FINAL_NOTIFICATION, "message"))
