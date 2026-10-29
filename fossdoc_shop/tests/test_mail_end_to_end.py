"""The whole way of a calculation: the endpoint of the app, the Notification, the mail queue, the SMTP server.

The dev bench has a mail catcher (Mailpit, `mailpit:8025`); without it the test is skipped.
"""

import json
import unittest
import urllib.request

import frappe
from frappe.tests.utils import FrappeTestCase

from fossdoc_shop.api import send_calculation
from fossdoc_shop.calculation import MARKER
from fossdoc_shop.setup import NOTIFICATION, ensure_calculation_mail
from fossdoc_shop.tests.seed import seed_settings

MAILPIT = "http://mailpit:8025/api/v1"


def mailpit(path, method="GET"):
	request = urllib.request.Request(MAILPIT + path, method=method)
	with urllib.request.urlopen(request, timeout=5) as response:
		data = response.read()
	return json.loads(data) if method == "GET" else None


class TestMailEndToEnd(FrappeTestCase):
	def setUp(self):
		try:
			mailpit("/messages", "DELETE")
		except OSError:
			raise unittest.SkipTest("the mail catcher of the dev bench is not reachable")
		frappe.db.delete("Email Queue")  # leftovers of other runs would be sent by the flush
		seed_settings()
		self.use_the_mail_catcher()
		frappe.flags.testing_email = True  # Frappe does not send mail in tests unless told to
		self.addCleanup(setattr, frappe.flags, "testing_email", False)
		frappe.delete_doc("Notification", NOTIFICATION, force=True)  # a fresh one, as an install makes it
		ensure_calculation_mail()

	@staticmethod
	def use_the_mail_catcher():
		"""The default outgoing account of the dev site sends to Mailpit (no TLS, no login)."""
		values = {
			"email_id": "noreply@fossdoc.test",
			"enable_outgoing": 1,
			"default_outgoing": 1,
			"smtp_server": "mailpit",
			"smtp_port": 1025,
			"use_tls": 0,
			"use_ssl_for_outgoing": 0,
			"always_use_account_email_id_as_sender": 1,
		}
		if frappe.db.exists("Email Account", "Dev Mail Catcher"):
			doc = frappe.get_doc("Email Account", "Dev Mail Catcher")
			doc.update(values)
			doc.save(ignore_permissions=True)
		else:
			frappe.get_doc(
				{"doctype": "Email Account", "email_account_name": "Dev Mail Catcher", **values}
			).insert(ignore_permissions=True)

	def test_a_calculation_sent_from_the_site_arrives_as_a_letter_with_the_pdf_offer(self):
		body = {
			"lang": "uk",
			"total": 200,
			"lines": [{"code": "resolution", "name": "Резолюції", "qty": 2, "unit": 100, "total": 200}],
		}
		frappe.set_user("Guest")
		try:
			send_calculation(
				sender="client@example.org", message=f"{MARKER}\n{json.dumps(body, ensure_ascii=False)}"
			)
		finally:
			frappe.set_user("Administrator")
		frappe.db.commit()

		from frappe.email.queue import flush

		# Frappe 16 holds a queued letter for ten seconds (the time to undo it): the flush takes only older ones
		frappe.db.sql("UPDATE `tabEmail Queue` SET creation = creation - INTERVAL 1 MINUTE")
		flush()
		messages = mailpit("/messages")["messages"]
		# the same finished letter goes to the client and (Cc) to sales: one message for each address, and nothing
		# else (no raw forward of the text)
		self.assertEqual(len(messages), 2, [(m["To"][0]["Address"], m["Subject"]) for m in messages])
		reply_to = []
		for item in messages:
			self.assertEqual(item["To"][0]["Address"], "client@example.org")
			self.assertEqual([c["Address"] for c in item["Cc"]], ["sales@test.example"])
			self.assertEqual(item["Attachments"], 1)
			reply_to.append([r["Address"] for r in mailpit(f"/message/{item['ID']}")["ReplyTo"]])
		# a reply goes to sales, not to the no-reply address that sends the letter; Frappe (15.132, 16) drops the
		# header from the copy that sales itself receives, where it would name the receiver
		self.assertIn(["sales@test.example"], reply_to)
		self.assertLessEqual({tuple(row) for row in reply_to}, {("sales@test.example",), ()})
		letters = messages
		letter = mailpit(f"/message/{letters[0]['ID']}")
		self.assertIn("Резолюції", letter["HTML"])
		self.assertIn("200\u00a0грн", letter["HTML"])
		self.assertEqual([a["ContentType"] for a in letter["Attachments"]], ["application/pdf"])
		# the offer has a name and not the random name of the Communication
		self.assertEqual(
			[a["FileName"] for a in letter["Attachments"]], ["Комерційна_пропозиція_TestDoc.pdf"]
		)
