"""The patch of M4c: what the earlier versions left on a site (the tag values, the ready mail and its fields) goes."""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.tests.utils import FrappeTestCase

from fossdoc_shop import setup
from fossdoc_shop.hosting import cart
from fossdoc_shop.patches import drop_hosting_tags_and_ready_mail as patch

OLD = patch.OLD_SENTENCE


class TestDropPatch(FrappeTestCase):
	def tearDown(self):
		# the custom fields are DDL: the inserts of the test were committed with it, so they are removed by hand
		patch.execute()
		frappe.db.commit()
		super().tearDown()

	def test_the_old_values_the_ready_mail_and_its_fields_are_removed_and_a_second_run_changes_nothing(self):
		frappe.db.sql(
			"INSERT INTO `tabSingles` (doctype, field, value) VALUES ('Hosting Settings', 'image_tag', %s),"
			" ('Hosting Settings', 'web_tag', %s)",
			("a" * 40, "b" * 40),
		)
		frappe.get_doc(
			{
				"doctype": "Notification",
				"name": patch.NOTIFICATION,
				"subject": "x",
				"document_type": "Sales Order",
				"event": "Custom",
				"channel": "Email",
				"message": "x",
			}
		).insert(ignore_permissions=True)
		create_custom_fields(
			{
				"Sales Order": [
					{"fieldname": "hosting_ready_state", "fieldtype": "Data", "label": "Ready e-mail"},
					{"fieldname": "hosting_ready_until", "fieldtype": "Datetime", "label": "Ready until"},
				]
			}
		)
		setup.ensure_payment_mail()
		name = setup.PAYMENT_NOTIFICATION
		kept = frappe.db.get_value("Notification", name, "message")
		frappe.db.set_value(
			"Notification", name, "message", kept.replace(patch.NEW_SENTENCE, OLD) + "<!--mine-->"
		)

		patch.execute()
		patch.execute()

		self.assertFalse(
			frappe.db.sql(
				"SELECT 1 FROM `tabSingles` WHERE doctype = 'Hosting Settings' AND field IN ('image_tag', 'web_tag')"
			)
		)
		self.assertFalse(frappe.db.exists("Notification", patch.NOTIFICATION))
		for field in patch.FIELDS:
			self.assertFalse(
				frappe.db.exists("Custom Field", {"dt": "Sales Order", "fieldname": field}), field
			)
		message = frappe.db.get_value("Notification", name, "message")
		self.assertIn(patch.NEW_SENTENCE, message)
		self.assertNotIn(OLD, message)
		self.assertTrue(message.endswith("<!--mine-->"))  # the managers' other edits stay
		self.assertTrue(frappe.get_meta("Sales Order").has_field(cart.SUBDOMAIN))
