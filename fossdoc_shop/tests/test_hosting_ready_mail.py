"""The "your server is ready" e-mail (plan 4.5): not before `done`, once, to the frozen administrator address, in the
language of the order, with the address of the server and the sentence about the one-time code, and nothing secret."""

import json
from datetime import timedelta
from unittest.mock import patch

import frappe

from fossdoc_shop import setup
from fossdoc_shop.hosting import cart, handover, ready_mail, state
from fossdoc_shop.tests.hosting_case import ADMIN, PAYER, HostedCase
from fossdoc_shop.tests.seed import seed_settings

# the steps of the sign-in as the host's web client shows them: the tab, the login word, the button, the 10 minutes
STEPS = {
	"uk": (
		"Оберіть вкладку «За кодом з пошти»",
		"введіть Administrator або свою адресу електронної пошти",
		"Натисніть «Надіслати код»",
		"Код діє 10 хвилин",
		"Пароля немає і він не потрібен",
		"лише у веб-версії",
	),
	"ru": (
		"Выберите вкладку «За кодом з пошти»",
		"введите Administrator или свой адрес электронной почты",
		"Нажмите «Надіслати код»",
		"Код действует 10 минут",
		"Пароля нет, и он не нужен",
		"только в веб-версии",
	),
	"en": (
		"Choose the tab «За кодом з пошти»",
		"type Administrator or your e-mail address",
		"Press «Надіслати код»",
		"The code is valid for 10 minutes",
		"There is no password and you do not need one",
		"only in the web version",
	),
}
SUBJECT = {
	"uk": "Ваш сервер FossDoc готовий",
	"ru": "Ваш сервер FossDoc готов",
	"en": "Your FossDoc server is ready",
}


class MailCase(HostedCase):
	def setUp(self):
		super().setUp()
		seed_settings()
		self.sent = []

		def capture(**kwargs):
			self.sent.append(kwargs)

		self.mail = patch.object(frappe, "sendmail", capture)
		self.mail.start()

	def tearDown(self):
		self.mail.stop()
		super().tearDown()

	def finished(self, name="tsth-acme", **fields):
		"""An order that is done (the owner's mark); the job of the mail is queued, not run."""
		order = self.make_order(name, **fields)
		self.pay(order)
		handover.handover(order)
		handover.mark(order, "done")
		frappe.db.commit()
		return order

	def ready(self, order):
		return frappe.db.get_value("Sales Order", order, cart.READY_STATE)


class TestOnce(MailCase):
	def test_nothing_is_sent_before_the_mark_and_the_job_of_the_mail_is_queued_by_the_mark_only(self):
		order = self.make_order()
		self.pay(order)
		handover.handover(order)

		self.assertEqual(ready_mail.deliver(order), "skipped")
		self.assertEqual(self.jobs("ready_mail.deliver"), [])
		self.assertEqual(self.sent, [])

		handover.mark(order, "done")
		(job,) = self.jobs("ready_mail.deliver")
		self.assertTrue(job["enqueue_after_commit"])
		self.assertEqual(self.sent, [])  # the mark only queues

	def test_the_mail_goes_out_once_even_when_the_mark_and_the_hook_are_repeated(self):
		order = self.finished()

		self.assertEqual(ready_mail.deliver(order), "sent")
		self.assertEqual(ready_mail.deliver(order), "skipped")
		self.assertFalse(handover.mark(order, "done"))
		self.assertEqual(ready_mail.deliver(order), "skipped")
		self.pay(order, "PAY-2")
		self.assertEqual(ready_mail.deliver(order), "skipped")

		self.assertEqual(len(self.sent), 1)
		self.assertEqual(self.ready(order), "sent")
		self.assertEqual(len(self.jobs("ready_mail.deliver")), 1)

	def test_the_recipient_is_the_frozen_address_even_when_the_payment_names_another(self):
		order = self.make_order()
		frappe.get_doc(
			{
				"doctype": "Payment Request",
				"reference_doctype": "Sales Order",
				"reference_name": order,
				"email_to": PAYER,
				"grand_total": 1,
			}
		).db_insert()
		self.pay(order)
		handover.handover(order)
		handover.mark(order, "done")

		ready_mail.deliver(order)

		self.assertEqual(self.sent[0]["recipients"], [ADMIN])
		self.assertNotIn(PAYER, json.dumps(self.sent, default=str))

	def test_an_order_of_a_name_that_is_already_deployed_sends_nothing(self):
		order = self.finished()
		frappe.db.set_value("Hosted Domain", "tsth-acme", "first_order", None)
		frappe.db.commit()

		self.assertEqual(ready_mail.deliver(order), "skipped")
		self.assertEqual(self.sent, [])

	def test_a_failed_send_sets_failed_and_only_the_owner_sends_again_and_only_once(self):
		order = self.finished()
		with patch.object(frappe, "sendmail", side_effect=RuntimeError(f"smtp down for {ADMIN}")):
			self.assertEqual(ready_mail.deliver(order), "failed")
		self.assertEqual(self.ready(order), "failed")
		self.assertEqual(ready_mail.deliver(order), "skipped")  # the job does not retry by itself

		self.assertTrue(ready_mail.send_again(order))
		self.assertEqual(ready_mail.deliver(order, again=True), "sent")
		self.assertFalse(ready_mail.send_again(order))  # only for `failed`
		self.assertEqual(ready_mail.deliver(order, again=True), "skipped")

		self.assertEqual(len(self.sent), 1)
		logs = json.dumps(frappe.get_all("Error Log", fields=["error", "method"]), default=str)
		self.assertNotIn(ADMIN, logs)

	def test_two_jobs_at_once_send_one_mail(self):
		from fossdoc_shop.tests.hosting_case import run_threads

		order = self.finished()
		site = frappe.local.site
		sent = []

		def deliver():
			with patch.object(frappe, "sendmail", lambda **kw: sent.append(kw)):
				return ready_mail.deliver(order)

		results, errors = run_threads(site, [deliver for _ in range(5)])

		self.assertEqual(errors, [])
		self.assertEqual(sorted(results).count("sent"), 1)
		self.assertEqual(len(sent), 1)

	def test_an_address_that_is_not_valid_any_more_is_a_failed_mail_and_no_letter(self):
		order = self.finished()
		frappe.db.set_value("Sales Order", order, cart.ADMIN_EMAIL, "Name <x@example.org>")
		frappe.db.commit()

		self.assertEqual(ready_mail.deliver(order), "failed")
		self.assertEqual(self.sent, [])


class TestText(MailCase):
	def render(self, lang):
		order = self.finished("tsth-" + lang, language=lang)
		ready_mail.deliver(order)
		return self.sent[-1]

	def test_the_letter_is_in_the_language_of_the_order_with_the_address_and_the_steps_of_the_sign_in(self):
		for lang in ("uk", "ru", "en"):
			with self.subTest(lang):
				mail = self.render(lang)
				text = mail["message"]
				self.assertEqual(mail["subject"], SUBJECT[lang])
				self.assertIn(f"https://tsth-{lang}.fossdoc.com", text)
				for step in STEPS[lang]:
					self.assertIn(step, " ".join(text.split()))
				self.assertIn(ADMIN, text)
				self.assertEqual(mail["recipients"], [ADMIN])

	def test_the_english_letter_has_the_real_steps_and_promises_no_password_and_no_other_client(self):
		text = " ".join(frappe.utils.strip_html_tags(self.render("en")["message"]).split())

		self.assertIn("Your server is ready: https://tsth-en.fossdoc.com", text)
		self.assertIn(f"type Administrator or your e-mail address: {ADMIN}", text)
		self.assertLess(text.index("Choose the tab"), text.index("Press"))
		self.assertLess(text.index("Press"), text.index("The code is valid"))
		self.assertIn("Do not share this code with anyone.", text)
		for word in ("OTP", "one-time", "desktop", "console", "Q-I1"):
			self.assertNotIn(word, text)

	def test_the_letter_names_no_technical_detail_for_a_customer(self):
		for lang in ("uk", "ru", "en"):
			with self.subTest(lang):
				text = frappe.utils.strip_html_tags(self.render(lang)["message"]).lower()
				for word in (
					"ssh",
					"docker",
					"sudo",
					"/srv",
					"workflow",
					".json",
					"terminal",
					"123",
					"пароль: ",
				):
					self.assertNotIn(word, text)

	def test_the_letter_has_no_licence_no_file_no_token_and_no_other_address(self):
		for lang in ("uk", "ru", "en"):
			with self.subTest(lang):
				mail = self.render(lang)
				shown = json.dumps(mail, default=str).lower()
				for word in ("licen", ".xml", "token", "/private", "attach", "secret", "pwd", "http://"):
					self.assertNotIn(word, shown)
				self.assertNotIn("attachments", mail)

	def test_the_notification_is_made_once_and_the_managers_copy_is_kept(self):
		self.assertTrue(frappe.db.exists("Notification", ready_mail.NOTIFICATION))
		self.assertEqual(frappe.db.get_value("Notification", ready_mail.NOTIFICATION, "event"), "Custom")
		frappe.db.set_value("Notification", ready_mail.NOTIFICATION, "message", "{{ info }} edited")
		setup.ensure_server_ready_mail()
		self.assertEqual(
			frappe.db.get_value("Notification", ready_mail.NOTIFICATION, "message"), "{{ info }} edited"
		)

		setup.ensure_server_ready_mail(overwrite=True)
		self.assertIn("ready_info", frappe.db.get_value("Notification", ready_mail.NOTIFICATION, "message"))
		from fossdoc_shop import hooks

		self.assertIn("fossdoc_shop.setup.ensure_server_ready_mail", hooks.after_install)
		self.assertIn("fossdoc_shop.setup.ensure_server_ready_mail", hooks.after_migrate)


class TestLease(MailCase):
	def test_a_mail_stuck_in_sending_becomes_failed_after_the_lease_and_a_live_one_is_left(self):
		stuck = self.finished("tsth-stuck")
		alive = self.finished("tsth-alive")
		for order, minutes in ((stuck, -1), (alive, 5)):
			state.ready_move(order, ("",), "sending", state.now() + timedelta(minutes=minutes))
		frappe.db.commit()

		result = ready_mail.retry(state.now())

		self.assertEqual((self.ready(stuck), self.ready(alive)), ("failed", "sending"))
		self.assertEqual(result["ready_failed"], 1)
		self.assertTrue(ready_mail.send_again(stuck))

	def test_a_server_that_is_done_whose_mail_was_never_started_gets_it_started_by_the_job(self):
		order = self.finished()
		self.enqueued.clear()

		handover.retry()

		(job,) = self.jobs("ready_mail.deliver")
		self.assertEqual(job["order"], order)
		ready_mail.deliver(order)
		self.enqueued.clear()
		handover.retry()
		self.assertEqual(self.jobs("ready_mail.deliver"), [])  # sent: nothing more

	def test_the_lease_of_the_mail_is_set_when_the_send_starts(self):
		order = self.finished()
		seen = []

		def look(**kwargs):
			seen.append(
				frappe.db.get_value("Sales Order", order, [cart.READY_STATE, cart.READY_UNTIL], as_dict=True)
			)

		with patch.object(frappe, "sendmail", look):
			ready_mail.deliver(order)

		self.assertEqual(seen[0][cart.READY_STATE], "sending")
		self.assertGreater(seen[0][cart.READY_UNTIL], state.now())
