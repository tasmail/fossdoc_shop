from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from fossdoc_shop import hooks
from fossdoc_shop.wiki_role import ROLE, keep_off_desk

CUSTOMER = "wiki-role-customer@example.com"
STAFF = "wiki-role-staff@example.com"


wiki_3 = patch("fossdoc_shop.wiki_role.wiki_3", return_value=True)


def user(email, *roles):
	doc = frappe.get_doc({"doctype": "User", "email": email, "first_name": "Wiki", "send_welcome_email": 0})
	doc.insert(ignore_permissions=True)
	if roles:
		doc.add_roles(*roles)
	return doc


def user_type(name):
	return frappe.db.get_value("User", name, "user_type")


class TestWikiRole(FrappeTestCase):
	def setUp(self):
		self.addCleanup(frappe.db.rollback)
		frappe.delete_doc_if_exists("Role", ROLE, force=True)

	def test_it_runs_before_the_patches_of_a_migration(self):
		self.assertIn("fossdoc_shop.wiki_role.keep_off_desk", hooks.before_migrate)

	@wiki_3
	def test_the_patch_of_wiki_leaves_a_customer_a_website_user_and_the_staff_on_the_desk(self):
		customer, staff = user(CUSTOMER, "Customer"), user(STAFF, "Sales User")

		keep_off_desk()
		# what the patch of Wiki does to every enabled user
		for name in (customer.name, staff.name, "Guest"):
			frappe.get_doc("User", name).add_roles(ROLE)

		self.assertEqual(user_type(customer.name), "Website User")
		self.assertEqual(user_type("Guest"), "Website User")
		self.assertEqual(user_type(staff.name), "System User")

	@wiki_3
	def test_a_site_migrated_without_it_is_mended(self):
		# the role as the sync of the DocTypes of Wiki makes it, and the grant of the patch
		frappe.get_doc({"doctype": "Role", "role_name": ROLE, "desk_access": 1}).insert()
		customer, staff = user(CUSTOMER, "Customer", ROLE), user(STAFF, "Sales User", ROLE)
		self.assertEqual(user_type(customer.name), "System User")

		keep_off_desk()
		keep_off_desk()

		self.assertEqual(user_type(customer.name), "Website User")
		self.assertEqual(user_type(staff.name), "System User")

	def test_wiki_2_is_left_alone(self):
		keep_off_desk()

		self.assertFalse(frappe.db.exists("Role", ROLE))
