"""What the customer sees of the server (plan 5), the owner's desk page, and what must never leak: the e-mail in
Version, Error Log, comments, and the freeze of the hosting fields against the saves of a stale document."""

import json
from datetime import datetime, timedelta
from unittest.mock import patch

import frappe

from fossdoc_shop import overrides
from fossdoc_shop.hosting import cart, desk, handover, package, ready_mail, state, status
from fossdoc_shop.tests.hosting_case import ADMIN, IMAGE, OTHER, WEB, HostedCase
from fossdoc_shop.tests.seed import use_language

TEXTS = {
	"preparing": {
		"uk": "Сервер готується; ви отримаєте лист, коли він буде готовий.",
		"ru": "Сервер готовится; вы получите письмо, когда он будет готов.",
		"en": "Your server is being prepared; you will get an e-mail when it is ready.",
	},
	"active": {"uk": "Працює", "ru": "Работает", "en": "Active"},
	"suspended": {"uk": "Призупинено", "ru": "Приостановлен", "en": "Suspended"},
	"removed": {"uk": "Видалено", "ru": "Удалён", "en": "Removed"},
	"refused": {
		"uk": "Оплату отримано. Ця адреса виявилась недоступною. Оберіть іншу на цій сторінці; доплачувати не потрібно.",
		"ru": "Оплата получена. Этот адрес оказался недоступен. Выберите другой на этой странице; доплачивать не нужно.",
		"en": "Payment received. This address turned out to be unavailable. Choose another one on this page; nothing more to pay.",
	},
	"name_lost": {
		"en": "Payment received. The address you chose is no longer available. Choose another one on this page; nothing more to pay.",
	},
}


class TestCustomerBlock(HostedCase):
	def load(self, order):
		return frappe.get_doc("Sales Order", order)

	def test_the_words_of_the_block_follow_the_state_of_the_order(self):
		for hosting_state, instance, word in (
			("paid", None, "preparing"),
			("handing_over", None, "preparing"),
			("handed_over", None, "preparing"),
			("started", None, "preparing"),
			("failed", None, "preparing"),  # the customer is not told of a failure
			("unknown", None, "preparing"),
			("done", None, "active"),
			("done", "suspended", "suspended"),
			("done", "removed", "removed"),
			("name_lost", None, "name_lost"),
			("refused", None, "refused"),
		):
			with self.subTest(hosting_state, instance=instance):
				self.assertEqual(status.kind(hosting_state, instance), word)
		self.assertIsNone(status.kind(None, None))
		self.assertIsNone(status.kind("", None))

	def test_the_texts_are_in_the_three_languages_of_the_plan(self):
		for word, by_lang in TEXTS.items():
			for lang, expected in by_lang.items():
				with self.subTest(word, lang=lang):
					use_language(self, lang)
					self.assertEqual(status.text(word), expected)

	def test_an_active_server_shows_its_address_and_the_end_of_the_licence_and_nothing_personal(self):
		order = self.make_order()
		self.pay(order)
		handover.handover(order)
		handover.mark(order, "done")
		frappe.db.commit()

		block = status.block(self.load(order))

		self.assertEqual(block["kind"], "active")
		self.assertEqual(block["address"], "https://tsth-acme.fossdoc.com")
		self.assertGreater(block["valid_until"], state.utcnow() + timedelta(days=50))
		self.assertFalse(block["choose"])
		self.assertNotIn(ADMIN, json.dumps(block, default=str))
		self.assertNotIn("Acme", json.dumps(block, default=str))

	def test_a_preparing_order_has_no_end_date_and_a_lost_name_offers_the_choice(self):
		order = self.make_order()
		self.pay(order)
		block = status.block(self.load(order))
		self.assertEqual((block["kind"], block["valid_until"], block["choose"]), ("preparing", None, False))

		lost = self.make_order("tsth-lost")
		frappe.db.set_value(
			"Hosted Domain", "tsth-lost", {"account": OTHER, "expires_at": state.now() + timedelta(minutes=9)}
		)
		frappe.db.commit()
		self.pay(lost)
		self.assertTrue(status.block(self.load(lost))["choose"])

	def test_a_licence_file_that_cannot_be_read_gives_no_end_date_and_does_not_break_the_page(self):
		order = self.make_order()
		self.pay(order)
		handover.handover(order)
		handover.mark(order, "done")
		with patch("fossdoc_shop.licensing.issued_file", side_effect=RuntimeError("disk")):
			block = status.block(self.load(order))

		self.assertEqual((block["kind"], block["valid_until"]), ("active", None))

	def test_an_order_that_is_not_a_rented_server_has_no_block(self):
		purchase = self.make_order("tsth-buy", items=(("FD-SEAT", 2),))
		frappe.db.set_value("Sales Order", purchase, cart.STATE, "done")
		frappe.db.commit()

		self.assertIsNone(status.block(self.load(purchase)))
		self.assertIsNone(status.block(frappe._dict(doctype="Quotation")))

	def test_the_page_context_carries_the_block_of_this_order_only(self):
		from fossdoc_shop.templates.pages import order as page

		order = self.make_order()
		other = self.make_order("tsth-other", account=OTHER)
		self.pay(other)
		context = frappe._dict(doc=self.load(order))

		with (
			patch("webshop.templates.pages.order.get_context", lambda ctx: None),
			patch("erpnext.accounts.utils.get_currency_precision", lambda: 2),
			patch("fossdoc_shop.payment_state.state_of", lambda *a, **k: None),
		):
			page.get_context(context)

		self.assertIsNone(context.hosting)  # not paid: no state, no block
		self.assertNotIn("tsth-other", json.dumps(context.get("hosting"), default=str))

	def test_the_template_renders_the_block_with_the_address_and_the_form_for_a_lost_name(self):
		template = frappe.get_app_path("fossdoc_shop", "templates", "pages", "order.html")
		with open(template, encoding="utf-8") as handle:
			source = handle.read()

		self.assertIn('id="hosting-status"', source)
		self.assertIn("fossdoc_shop.hosting.api.choose_name", source)
		self.assertNotIn("hosting_admin_email", source)
		self.assertNotIn("hosting_note", source)


class TestDesk(HostedCase):
	def as_manager(self):
		frappe.set_user("Administrator")

	def test_every_method_is_for_the_system_manager_only(self):
		order = self.make_order()
		calls = (
			lambda: desk.orders(),
			lambda: desk.get_package(order),
			lambda: desk.download(order, "x"),
			lambda: desk.mark(order, "done"),
			lambda: desk.requeue(order),
			lambda: desk.set_instance(order, "removed"),
			lambda: desk.send_ready_again(order),
		)
		for user in ("Guest", OTHER):
			frappe.set_user(user)
			for call in calls:
				with self.subTest(user), self.assertRaises(frappe.PermissionError):
					call()
		frappe.set_user("Administrator")

	def test_the_page_and_its_methods_are_restricted_to_the_system_manager(self):
		page = frappe.get_doc("Page", "hosting-handover")
		self.assertEqual([r.role for r in page.roles], ["System Manager"])
		for name in (
			"orders",
			"get_package",
			"download",
			"mark",
			"requeue",
			"set_instance",
			"send_ready_again",
		):
			self.assertIn(getattr(desk, name), frappe.whitelisted)
		self.assertNotIn(desk.attention, frappe.whitelisted)

	def test_the_orders_are_listed_by_state_and_the_ones_that_need_the_owner_come_first(self):
		fine = self.make_order("tsth-fine")
		self.pay(fine)
		handover.handover(fine)
		failed = self.make_order("tsth-bad")
		self.pay(failed)
		frappe.db.set_value("Sales Order", failed, {cart.STATE: "failed", cart.NOTE: "licence"})
		frappe.db.commit()

		data = desk.orders()

		self.assertEqual([r["name"] for r in data["groups"]["handed_over"]], [fine])
		self.assertEqual([r["name"] for r in data["groups"]["failed"]], [failed])
		self.assertEqual(data["groups"]["failed"][0]["attention"], "failed")
		self.assertEqual(data["attention"], 1)
		self.assertEqual((data["transport"], data["transport_fallback"]), ("manual", False))

	def test_a_paid_order_that_was_not_handed_over_is_flagged_after_the_time_of_the_retry_job(self):
		order = self.make_order()
		self.pay(order)
		self.assertIsNone(desk.orders()["groups"]["paid"][0]["attention"])

		frappe.db.set_value("Sales Order", order, cart.PAID_AT, state.utcnow() - timedelta(minutes=20))
		frappe.db.commit()

		self.assertEqual(desk.orders()["groups"]["paid"][0]["attention"], "not_handed_over")

	def test_an_order_that_is_late_by_the_settings_is_flagged_and_a_failed_mail_too(self):
		at = state.utcnow()
		old = frappe._dict({cart.STATE: "handed_over", cart.PAID_AT: at - timedelta(hours=25)})
		new = frappe._dict({cart.STATE: "handed_over", cart.PAID_AT: at - timedelta(hours=1)})

		self.assertEqual(desk.attention(old, at, 24), "late")
		self.assertIsNone(desk.attention(new, at, 24))
		self.assertEqual(
			desk.attention(frappe._dict({cart.STATE: "done", cart.READY_STATE: "failed"}), at, 24),
			"ready_mail",
		)
		self.assertIsNone(
			desk.attention(frappe._dict({cart.STATE: "done", cart.READY_STATE: "sent"}), at, 24)
		)
		self.assertEqual(
			desk.attention(
				frappe._dict({cart.STATE: "handed_over", cart.NOTE: "transport_fallback"}), at, 24
			),
			"transport_fallback",
		)

	def test_the_package_of_an_order_is_shown_with_the_files_the_commands_and_the_mode_note(self):
		order = self.make_order()
		self.pay(order)
		handover.handover(order)

		data = desk.get_package(order)

		self.assertEqual(data["names"][1], "tsth-acme.fossdoc.com.json")
		self.assertEqual(json.loads(data["init_text"]), {"admin_email": ADMIN})
		self.assertEqual(data["inputs"]["domain"], "tsth-acme.fossdoc.com")
		self.assertEqual((data["inputs"]["image_tag"], data["inputs"]["web_tag"]), (IMAGE, WEB))
		self.assertNotIn("host", data["inputs"])
		self.assertIn("-m 600", data["file_mode_note"])
		self.assertEqual(len(data["commands"]), 4)
		self.assertTrue(data["commands"][0].startswith("ssh node1 "))
		self.assertEqual(data["workflow"], data["commands"][3])
		self.assertEqual((data["extension"], data["missing_tags"], data["department"]), (False, [], "Acme"))
		self.assertEqual(
			[g["mark"] for g in data["result_guide"]],
			["started", "done", "refused", "failed", "no RESULT line"],
		)
		self.assertTrue(any("RESULT" in line for line in data["follow_commands"]))
		self.assertFalse(data["account_has_signed_in"])
		frappe.db.set_value("User", ADMIN, "last_login", frappe.utils.now())
		self.assertTrue(desk.get_package(order)["account_has_signed_in"])

	def test_without_the_tags_the_package_has_no_workflow_command_and_the_order_is_flagged(self):
		order = self.make_order()
		self.pay(order)
		handover.handover(order)
		self.configure(image_tag="", web_tag=IMAGE)

		data = desk.get_package(order)
		listed = desk.orders()

		self.assertEqual(data["missing_tags"], ["image_tag"])
		self.assertIsNone(data["workflow"])
		self.assertEqual(len(data["commands"]), 3)
		self.assertNotIn("gh workflow", "\n".join(data["commands"]))
		self.assertEqual(listed["groups"]["handed_over"][0]["attention"], "tags_missing")
		self.assertEqual(listed["attention"], 1)

		self.configure(image_tag=IMAGE, web_tag=WEB)
		self.assertIsNone(desk.orders()["groups"]["handed_over"][0]["attention"])

	def test_an_order_of_a_server_that_exists_is_an_extension_and_never_waits_for_the_tags(self):
		first = self.make_order("tsth-first")
		second = self.make_order("tsth-ext")
		# the name of the second order was first ordered by the first one: it is a new licence of that server
		self.pay(second)
		frappe.db.set_value("Hosted Domain", "tsth-ext", "first_order", first)
		handover.handover(second)
		self.configure(image_tag="", web_tag="")

		data = desk.get_package(second)

		self.assertEqual((data["extension"], data["action"], data["missing_tags"]), (True, "deploy", []))
		self.assertEqual(len(data["names"]), 1)  # the licence file only: no init file
		self.assertIsNone(data["init_text"])
		self.assertEqual(data["inputs"]["image_tag"], package.CURRENT_IMAGE_TAG)
		self.assertNotIn("<", data["workflow"])  # a paste must not become a shell redirect
		self.assertIn("-f action=deploy", data["workflow"])
		self.assertNotIn("update-licence", json.dumps(data))
		rows = [r for g in desk.orders()["groups"].values() for r in g if r["name"] == second]
		self.assertNotEqual(rows[0]["attention"], "tags_missing")

	def test_the_flag_of_the_tags_belongs_to_the_waiting_states_only(self):
		at = state.utcnow()
		for word, flagged in (("handed_over", True), ("started", True), ("paid", True), ("done", False)):
			with self.subTest(word):
				row = frappe._dict({cart.STATE: word, cart.PAID_AT: at})
				self.assertEqual(desk.attention(row, at, 24, True) == "tags_missing", flagged)
		self.assertIsNone(desk.attention(frappe._dict({cart.STATE: "handed_over", cart.PAID_AT: at}), at, 24))

	def test_the_page_reads_and_does_not_make_a_licence(self):
		from fossdoc_shop import licensing

		order = self.make_order()
		self.pay(order)
		licensing.license_key = lambda: ""  # the payment could not make it
		handover.handover(order)
		licensing.license_key = lambda: self.key  # a GET now must still not make one
		before = frappe.db.count("File", {"attached_to_name": order})

		with self.assertRaises(frappe.ValidationError):
			desk.get_package(order)

		self.assertEqual(frappe.db.count("File", {"attached_to_name": order}), before)

	def test_a_file_is_downloaded_by_its_name_and_a_foreign_name_is_not_found(self):
		order = self.make_order()
		self.pay(order)
		handover.handover(order)
		name = package.build(order).init_name

		desk.download(order, name)
		self.assertEqual(frappe.response["type"], "download")
		self.assertEqual(frappe.response["filename"], name)
		self.assertEqual(json.loads(frappe.response["filecontent"])["admin_email"], ADMIN)
		with self.assertRaises(frappe.DoesNotExistError):
			desk.download(order, "../../etc/passwd")

	def test_the_marks_run_the_machine_and_a_mark_that_does_not_apply_says_so(self):
		order = self.make_order()
		self.pay(order)
		handover.handover(order)

		self.assertTrue(desk.mark(order, "started"))
		self.assertTrue(desk.mark(order, "done", "ok"))
		self.assertFalse(desk.mark(order, "failed", "late"))
		with self.assertRaises(frappe.ValidationError):
			desk.mark(order, "hacked")
		self.assertEqual(self.hosting_state(order), "done")

	def test_the_mark_refused_blocks_the_name_and_a_failed_one_can_be_sent_again(self):
		order = self.make_order()
		self.pay(order)
		handover.handover(order)
		desk.mark(order, "failed", "down")
		self.assertTrue(desk.requeue(order))
		handover.handover(order)
		desk.mark(order, "refused", "exists")

		self.assertEqual(self.domain("tsth-acme")["status"], "blocked")

	def test_the_owner_sends_the_ready_mail_again_from_the_page_only_when_it_failed(self):
		order = self.make_order()
		self.pay(order)
		handover.handover(order)
		desk.mark(order, "done")
		self.assertFalse(desk.send_ready_again(order))
		frappe.db.set_value("Sales Order", order, cart.READY_STATE, "failed")
		frappe.db.commit()

		self.assertTrue(desk.send_ready_again(order))
		self.assertTrue(self.jobs("ready_mail.deliver")[-1]["again"])


class TestNoLeaks(HostedCase):
	"""The administrator e-mail is personal data: never in Version, the Error Log, a comment or an alert."""

	SECRET = "planted-leak-check@example.org"

	def everything_written(self):
		tables = {
			"Version": "SELECT data FROM `tabVersion`",
			"Error Log": "SELECT CONCAT(IFNULL(method,''), IFNULL(error,'')) FROM `tabError Log`",
			"Comment": "SELECT content FROM `tabComment`",
			"Activity Log": "SELECT subject FROM `tabActivity Log`",
			"Notification Log": "SELECT subject FROM `tabNotification Log`",
			"ToDo": "SELECT description FROM `tabToDo`",
		}
		return {name: " ".join(str(r[0]) for r in frappe.db.sql(sql)) for name, sql in tables.items()}

	def test_the_planted_address_is_not_written_anywhere_by_the_whole_way(self):
		self.sent = []
		order = self.make_order(account=ADMIN, admin_email=self.SECRET)
		self.pay(order)
		self.pay(order, "PAY-2")
		handover.handover(order)
		handover.mark(order, "started", "a reason")
		frappe.db.set_value("Sales Order", order, cart.NOTE, "x")
		doc = frappe.get_doc("Sales Order", order)
		doc.customer_name = doc.customer_name  # a save of a stale-free document
		with patch.object(frappe, "sendmail", lambda **kw: self.sent.append(kw)):
			handover.mark(order, "done")
			ready_mail.deliver(order)
		with patch.object(frappe, "sendmail", side_effect=RuntimeError(self.SECRET)):
			handover.set_instance(order, "suspended")
			frappe.db.set_value("Sales Order", order, cart.READY_STATE, "failed")
			ready_mail.deliver(order, again=True)
		frappe.db.commit()

		self.assertEqual(self.sent[0]["recipients"], [self.SECRET])  # it is used where it must be
		for name, text in self.everything_written().items():
			self.assertNotIn(self.SECRET, text, name)

	def test_the_hosted_domain_keeps_no_history(self):
		self.assertFalse(frappe.get_meta("Hosted Domain").track_changes)
		order = self.make_order(admin_email=self.SECRET)
		self.pay(order)
		handover.handover(order)

		self.assertEqual(frappe.db.count("Version", {"ref_doctype": "Hosted Domain"}), 0)

	def test_a_save_of_the_order_after_the_payment_does_not_put_the_address_into_the_history(self):
		order = self.make_order(admin_email=self.SECRET)
		self.pay(order)
		doc = frappe.get_doc("Sales Order", order)
		doc.flags.ignore_validate_update_after_submit = True
		doc.set("customer_name", "Another")
		doc.save(ignore_permissions=True)
		frappe.db.commit()

		self.assertNotIn(self.SECRET, self.everything_written()["Version"])


class TestFreeze(HostedCase):
	def with_payment_request(self, order):
		frappe.get_doc(
			{
				"doctype": "Payment Request",
				"reference_doctype": "Sales Order",
				"reference_name": order,
				"grand_total": 1,
			}
		).db_insert()
		frappe.db.commit()

	def test_the_app_moves_the_state_by_database_updates_which_the_freeze_does_not_see(self):
		order = self.make_order()
		self.with_payment_request(order)

		self.pay(order)  # `hosting_state` and `hosting_paid_at` change by UPDATE
		handover.handover(order)

		doc = frappe.get_doc(
			"Sales Order", order
		)  # loaded after the moves: the saved document agrees with the table
		doc.set("customer_name", "Changed name")
		doc.save(ignore_permissions=True)
		self.assertEqual(self.hosting_state(order), "handed_over")

	def test_a_stale_document_cannot_write_the_old_state_or_control_fields_back(self):
		order = self.make_order()
		self.with_payment_request(order)
		stale = frappe.get_doc("Sales Order", order)  # loaded before the payment
		self.pay(order)
		attempt = state.claim(order)
		frappe.db.commit()
		self.assertEqual(attempt, 0)

		stale.set("customer_name", "Stale save")
		# the frozen STATE is the M2 rule: a stale `hosting_state` is refused ...
		with self.assertRaises(frappe.ValidationError):
			stale.save(ignore_permissions=True)
		# ... and the control fields are put back from the table, never written from the old copy
		fresh = frappe.get_doc("Sales Order", order)
		fresh.hosting_lease_until = None
		fresh.hosting_attempt = 9
		fresh.hosting_ready_state = "sent"
		cart.keep_control_fields(fresh)
		self.assertEqual(fresh.hosting_attempt, 0)
		self.assertEqual(fresh.hosting_ready_state or "", "")
		self.assertIsNotNone(fresh.hosting_lease_until)

	def test_the_frozen_fields_stay_frozen_for_the_name_the_organisation_and_the_address(self):
		order = self.make_order()
		self.with_payment_request(order)
		doc = frappe.get_doc("Sales Order", order)
		doc.hosting_admin_email = "x@example.org"

		with self.assertRaises(frappe.ValidationError):
			doc.save(ignore_permissions=True)

	def test_the_control_fields_are_made_by_the_app_on_the_order_and_not_on_the_quotation(self):
		for field in cart.CONTROL_FIELDS:
			self.assertTrue(frappe.get_meta("Sales Order").has_field(field), field)
			self.assertFalse(frappe.get_meta("Quotation").has_field(field), field)
		self.assertEqual(
			frappe.get_meta("Sales Order").get_field(cart.READY_STATE).options.split("\n"),
			["", *cart.READY_STATES],
		)

	def test_a_new_order_without_the_rental_line_drops_the_hosting_values_and_ends_the_carts_reservation(
		self,
	):
		self.reserve("tsth-cart", ADMIN)
		doc = frappe.get_doc(
			{
				"doctype": "Sales Order",
				"customer": self.customer,
				"contact_email": ADMIN,
				"items": [{"item_code": "FD-SEAT", "qty": 1}],
				cart.SUBDOMAIN: "tsth-cart",
				cart.ORG_NAME: "Acme",
				cart.ADMIN_EMAIL: ADMIN,
				cart.NOTE: "x",
			}
		)
		doc.set("__islocal", True)

		cart.clear_stale_fields(doc)

		self.assertEqual([doc.get(f) for f in (*cart.FIELDS, *cart.CONTROL_FIELDS)], [None] * 11)
		self.assertLessEqual(frappe.db.get_value("Hosted Domain", "tsth-cart", "expires_at"), state.now())

	def test_the_payment_request_hook_calls_the_hand_over_before_the_letter_with_the_time_of_the_payment(
		self,
	):
		order = []
		paid = overrides.PaymentRequest.__new__(overrides.PaymentRequest)
		with (
			patch.object(
				overrides.PaymentRequest.__mro__[1],
				"set_as_paid",
				lambda self: order.append("booked") or "pe",
			),
			patch("fossdoc_shop.overrides.issue_license", lambda req, at=None: order.append(("licence", at))),
			patch("fossdoc_shop.overrides.send_payment_letter", lambda req: order.append("letter")),
			patch(
				"fossdoc_shop.overrides.start_handover", lambda req, at=None: order.append(("handover", at))
			),
		):
			result = paid.set_as_paid()

		self.assertEqual(result, "pe")
		self.assertEqual(
			[o if isinstance(o, str) else o[0] for o in order], ["booked", "licence", "handover", "letter"]
		)
		self.assertEqual(order[1][1], order[2][1])  # the same moment goes to the licence and to the hand-over
		self.assertIsNotNone(order[1][1])


class TestBlockTemplate(HostedCase):
	"""The block of the order page, rendered alone (the page itself extends the web template of Frappe)."""

	def block(self, **hosting):
		path = frappe.get_app_path("fossdoc_shop", "templates", "pages", "order.html")
		with open(path, encoding="utf-8") as handle:
			source = handle.read()
		fragment = source.split("{# hosting-begin: the server of a rental (hosting/status.py) #}", 1)[
			1
		].split("{# hosting-end #}", 1)[0]
		doc = frappe._dict(name="SAL-ORD-1", language="uk", get=lambda key, default=None: "uk")
		return frappe.render_template(fragment, {"hosting": hosting or None, "doc": doc})

	def test_an_active_server_is_a_link_with_the_end_date_and_has_no_form(self):
		html = self.block(
			kind="active",
			address="https://a.fossdoc.com",
			text="Працює",
			choose=False,
			valid_until=datetime(2027, 1, 31),
		)

		self.assertIn('href="https://a.fossdoc.com"', html)
		self.assertIn("Працює", html)
		self.assertIn("2027", html)
		self.assertNotIn("choose-name", html)

	def test_a_lost_name_shows_the_form_that_posts_to_the_method_of_the_shop_and_the_name_is_not_a_link(self):
		html = self.block(
			kind="name_lost",
			address="https://a.fossdoc.com",
			text="Оплату отримано.",
			choose=True,
			valid_until=None,
		)

		self.assertIn('id="choose-name"', html)
		self.assertIn('data-order="SAL-ORD-1"', html)
		self.assertNotIn('href="https://a.fossdoc.com"', html)

	def test_the_text_of_the_customer_is_escaped_and_no_block_without_a_server(self):
		html = self.block(
			kind="preparing",
			address="https://a.fossdoc.com",
			text="<script>x</script>",
			choose=False,
			valid_until=None,
		)

		self.assertNotIn("<script>x", html)
		self.assertEqual(self.block().strip(), "")
