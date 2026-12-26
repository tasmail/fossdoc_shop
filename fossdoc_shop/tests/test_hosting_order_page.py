"""The order page of a rented server in the words of the customer: the breadcrumb in the language of the page, the name of
the item and not the code of the shop, a plain status of the server in the badge, and no version of the server in the licence block."""

import csv
from datetime import datetime
from pathlib import Path

import frappe

from fossdoc_shop import licensing
from fossdoc_shop.hosting import cart, handover, status
from fossdoc_shop.patches import drop_server_version_from_orders as patch
from fossdoc_shop.tests.hosting_case import HostedCase
from fossdoc_shop.tests.seed import use_language

ROOT = Path(frappe.get_app_path("fossdoc_shop"))
HTML = (ROOT / "templates" / "pages" / "order.html").read_text(encoding="utf-8")


class TestTheBadge(HostedCase):
	def test_every_state_of_a_server_has_a_plain_badge_in_three_languages(self):
		expected = {
			status.UNPAID: {"uk": "Очікує оплати", "ru": "Ожидает оплаты", "en": "Awaiting payment"},
			status.PREPARING: {
				"uk": "Оплачено, сервер створюється",
				"ru": "Оплачено, сервер создаётся",
				"en": "Paid, the server is being created",
			},
			status.UPDATING: {
				"uk": "Оплачено, ліцензія оновлюється",
				"ru": "Оплачено, лицензия обновляется",
				"en": "Paid, the licence is being updated",
			},
			status.ACTIVE: {"uk": "Сервер працює", "ru": "Сервер работает", "en": "The server works"},
			status.SUSPENDED: {"uk": "Призупинено", "ru": "Приостановлен", "en": "Suspended"},
			status.REMOVED: {"uk": "Видалено", "ru": "Удалён", "en": "Removed"},
			status.NAME_LOST: {"uk": "Потрібна увага", "ru": "Нужно внимание", "en": "Needs attention"},
			status.REFUSED: {"uk": "Потрібна увага", "ru": "Нужно внимание", "en": "Needs attention"},
		}
		for word, languages in expected.items():
			for lang, text in languages.items():
				use_language(self, lang)
				with self.subTest(word=word, lang=lang):
					self.assertEqual(status.badge(word)[0], text)
		for word in expected:
			self.assertIn(status.badge(word)[1], ("blue", "green", "orange", "darkgrey"))

	def test_an_unpaid_order_of_a_server_is_awaiting_payment_and_not_to_deliver_and_bill(self):
		use_language(self, "uk")
		order = self.make_order()
		doc = frappe.get_doc("Sales Order", order)
		doc.docstatus = 1  # a submitted order, as the customer sees it before he pays

		self.assertEqual(status.badge_of(doc), ("Очікує оплати", "orange"))

	def test_the_badge_follows_the_order_from_the_payment_to_the_working_server(self):
		use_language(self, "uk")
		order = self.make_order()
		self.pay(order)
		self.assertEqual(self.badge(order), "Оплачено, сервер створюється")
		handover.handover(order)
		handover.mark(order, "done")
		self.assertEqual(self.badge(order), "Сервер працює")

	def test_a_new_licence_in_the_making_says_it_is_being_updated(self):
		use_language(self, "uk")
		first = self.make_order("tsth-first")
		self.pay(first)
		handover.handover(first)
		handover.mark(first, "done")
		new = self.make_order(
			"tsth-first", reserve=False, hosting_action=cart.UPDATE_LICENCE, hosting_kind="renew"
		)
		self.pay(new)

		self.assertEqual(self.badge(new), "Оплачено, ліцензія оновлюється")

	def test_the_badge_of_anything_that_is_not_a_rented_server_is_the_stock_one(self):
		plain = frappe._dict(doctype="Sales Order", docstatus=1, items=[frappe._dict(item_code="BOOK-1")])
		self.assertIsNone(status.badge_of(plain))
		self.assertIsNone(status.badge_of(frappe._dict(doctype="Quotation", docstatus=1)))
		order = self.make_order()
		draft = frappe.get_doc("Sales Order", order)
		draft.docstatus = 0
		self.assertIsNone(status.badge_of(draft))

	def badge(self, order):
		doc = frappe.get_doc("Sales Order", order)
		doc.docstatus = 1
		return status.badge_of(doc)[0]

	def test_the_template_shows_the_badge_of_the_server_and_keeps_the_stock_one_for_every_other_document(
		self,
	):
		start = HTML.index('id="order-badge"')
		badge = HTML[start - 260 : start + 500]

		self.assertIn("{{ badge[0] }}", badge)
		self.assertIn("{% if badge %}", badge)
		self.assertIn("_(doc.get('indicator_title')) or _(doc.status) or _(\"Submitted\")", HTML)
		self.assertIn('id="hosting-status"', HTML)  # the block of the server stays
		context_source = (ROOT / "templates" / "pages" / "order.py").read_text(encoding="utf-8")
		self.assertIn("context.badge = status.badge_of(doc)", context_source)


class TestTheItemName(HostedCase):
	def test_an_item_of_the_shop_shows_its_name_and_not_its_code(self):
		named = frappe._dict(item_code="FD-RENT-SEAT", item_name="Оренда сервера FossDoc", description="x")
		same = frappe._dict(
			item_code="FD-RENT-SEAT",
			item_name="FD-RENT-SEAT",
			description="<div>Оренда: місце</div>\n<p>2</p>",
		)
		bare = frappe._dict(item_code="FD-DB-mysql", item_name="FD-DB-mysql", description="")
		other = frappe._dict(item_code="BOOK-1", item_name="A book", description="d")

		self.assertEqual(status.item_title(named), "Оренда сервера FossDoc")
		self.assertEqual(status.item_title(same), "Оренда: місце")
		self.assertEqual(status.item_title(bare), "FD-DB-mysql")  # nothing better to say
		self.assertEqual(
			status.item_title(other), "BOOK-1"
		)  # the stock page is unchanged for what is not ours

	def test_the_order_page_context_gives_every_row_the_title_and_the_macro_prints_it(self):
		self.assertIn("(d.customer_title or d.item_code)|e", HTML)
		context_source = (ROOT / "templates" / "pages" / "order.py").read_text(encoding="utf-8")
		self.assertIn("row.customer_title = status.item_title(row)", context_source)
		self.assertNotIn("{{ d.item_code }}", HTML)


class TestTheBreadcrumb(HostedCase):
	def test_the_parents_of_the_page_are_translated_and_the_word_orders_is_in_every_language(self):
		self.assertIn('_(parent.title or parent.label or parent.name or "")', HTML)
		# the dev bench does not compile the .po files of Frappe: the shop's own files are what is read here; Ukrainian is
		# ERPNext's own (test_standard_translations.py)
		words = {"ru": "Заказы"}
		for lang, word in words.items():
			rows = {
				r[0]: r[1]
				for r in csv.reader((ROOT / "translations" / f"{lang}.csv").open(encoding="utf-8"))
				if len(r) > 1
			}
			self.assertEqual(rows["Orders"], word, lang)
			self.assertTrue(rows["Invoices"] and rows["Quotations"], lang)


class TestTheLicenceBlock(HostedCase):
	def spec(self, rental):
		if rental:
			return licensing.rental_spec(
				"Firm", 7, "7.4", licensing.Rental(2, datetime(2026, 11, 28, 10, 0, 0))
			)
		return licensing.Spec(owner="Firm", users=7, version="7.4", tags=["History"])

	def test_the_lines_for_the_customer_have_the_users_and_never_a_version_or_the_end_of_the_licence(self):
		for lang, users in {"uk": "Користувачів: 7", "ru": "Пользователей: 7", "en": "Users: 7"}.items():
			use_language(self, lang)
			rental = self.spec(True).lines()
			with self.subTest(lang):
				self.assertEqual(rental, [users])
				text = " ".join(rental + self.spec(False).lines())
				self.assertNotIn("7.4", text)
				for word in ("Версі", "Версия", "version", "Version", "Діє до", "Valid until", "2027"):
					self.assertNotIn(word, text)

	def test_the_version_is_still_in_the_licence_file(self):
		self.assertIn(b"<Version>7.4</Version>", licensing.generate(self.spec(True), _key()))

	def test_the_patch_takes_the_version_line_out_of_the_orders_that_have_it_once(self):
		order = self.make_order()
		for text in (
			"<b>Ліцензія FossDoc</b><br>Користувачів: 7<br>Версія сервера: 7.4",
			"<b>Лицензия</b><br>Пользователей: 7<br>Версия сервера: 7.4<br>Модули: A",
			"<b>Licence</b><br>Users: 7<br>Server version: 7.4",
		):
			frappe.db.set_value("Sales Order", order, "terms", text)
			patch.execute()
			patch.execute()
			cleaned = frappe.db.get_value("Sales Order", order, "terms")
			self.assertNotIn("7.4", cleaned)
			self.assertIn("7", cleaned)
		self.assertEqual(frappe.db.get_value("Sales Order", order, "terms"), "<b>Licence</b><br>Users: 7")


class TestTheServersPageTexts(HostedCase):
	def test_every_text_of_the_page_is_in_the_three_languages(self):
		html = (ROOT / "templates" / "pages" / "my_servers.html").read_text(encoding="utf-8")
		code = (ROOT / "templates" / "pages" / "my_servers.py").read_text(encoding="utf-8")
		import re

		texts = set(re.findall(r'_\("([^"]+)"\)', html + code))
		self.assertIn(
			"Кожна оплата — за один місяць. Продовження оплачується за всі місця сервера; додаткові місця — за один повний місяць, термін «Оплачено до» не змінюється.",
			texts,
		)
		self.assertNotIn("Діє до", texts)
		for lang in ("ru", "en"):
			rows = {
				r[0]: r[1]
				for r in csv.reader((ROOT / "translations" / f"{lang}.csv").open(encoding="utf-8"))
				if len(r) > 1
			}
			for text in texts:
				with self.subTest(lang=lang, text=text[:30]):
					self.assertTrue(rows.get(text), text)
					if text not in (
						"Сервер",
						"Статус",
						"Дата",
						"Оплата",
						"Оплачено до",
					):  # the same words in Russian
						self.assertNotEqual(rows[text], text)


def json_of(texts) -> str:
	return " ".join(texts)


def _key():
	from cryptography.hazmat.primitives.asymmetric import rsa

	from fossdoc_shop.tests.test_licensing import key_xml

	return key_xml(rsa.generate_private_key(public_exponent=65537, key_size=2048))
