"""The entry points to "Мої сервери": the item of the portal menu (the left menu of the customer portal), the page that
shows that menu, and the link on the order page. The menu is read the way Frappe reads it for a page: `get_portal_sidebar_items`
for the session user, and rendered with the template of the sidebar."""

from pathlib import Path

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.website.utils import get_portal_sidebar_items

from fossdoc_shop import setup

CUSTOMER = "portal-menu-customer@example.org"
STAFF = "portal-menu-staff@example.org"
ROUTE = setup.PORTAL_ROUTE


def make_user(email, roles=()):
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": "Menu", "send_welcome_email": 0}
		).insert(ignore_permissions=True)
	user = frappe.get_doc("User", email)
	for role in roles:
		user.add_roles(role)
	return user


class MenuCase(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		make_user(CUSTOMER, ["Customer"])
		make_user(STAFF)
		self.enabled_before = frappe.db.get_single_value("Hosting Settings", "enabled")
		settings = frappe.get_doc("Portal Settings")
		settings.set("menu", [row for row in settings.menu if row.route != ROUTE])
		settings.save(ignore_permissions=True)
		self.addCleanup(self.restore)

	def restore(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.db.set_single_value("Hosting Settings", "enabled", self.enabled_before)
		frappe.db.commit()
		frappe.clear_cache()

	def items(self, user):
		frappe.set_user(user)
		frappe.clear_cache()
		try:
			return [item for item in get_portal_sidebar_items() if item.get("route") == ROUTE]
		finally:
			frappe.set_user("Administrator")

	def rendered(self, user):
		frappe.set_user(user)
		frappe.clear_cache()
		try:
			return frappe.render_template(
				"templates/includes/web_sidebar.html",
				{"sidebar_items": get_portal_sidebar_items(), "pathname": "my-servers"},
			)
		finally:
			frappe.set_user("Administrator")

	def turn(self, on):
		doc = frappe.get_doc("Hosting Settings")
		doc.enabled = 1 if on else 0
		doc.save()

	def row(self):
		return [r for r in frappe.get_doc("Portal Settings").menu if r.route == ROUTE]


class TestThePortalMenu(MenuCase):
	def test_the_item_is_made_once_with_the_route_the_role_and_a_name_that_stays(self):
		setup.ensure_portal_menu()
		setup.ensure_portal_menu()
		setup.ensure_portal_menu()

		(row,) = self.row()
		self.assertEqual((row.title, row.route, row.role), ("Мої сервери", "/my-servers", "Customer"))
		self.assertEqual(
			row.reference_doctype, "Hosted Domain"
		)  # a name that exists: Frappe keeps the item at every sync
		frappe.get_doc("Portal Settings").sync_menu()  # what the migration does with the menu
		self.assertEqual(len(self.row()), 1)

	def test_it_is_shown_to_a_logged_in_customer_only_while_the_hosting_is_on(self):
		self.turn(False)
		setup.ensure_portal_menu()
		self.assertEqual(self.items(CUSTOMER), [])
		self.assertEqual(self.row()[0].enabled, 0)

		self.turn(True)  # the switch of the hosting shows the item
		(item,) = self.items(CUSTOMER)
		self.assertEqual((item["title"], item["route"]), ("Мої сервери", "/my-servers"))

		self.turn(False)
		self.assertEqual(self.items(CUSTOMER), [])

	def test_a_guest_and_a_user_who_is_not_a_customer_never_see_it(self):
		self.turn(True)
		setup.ensure_portal_menu()

		self.assertEqual(self.items("Guest"), [])
		self.assertEqual(self.items(STAFF), [])
		self.assertNotIn("/my-servers", self.rendered("Guest"))
		self.assertNotIn("/my-servers", self.rendered(STAFF))
		self.assertEqual(len(self.items(CUSTOMER)), 1)

	def test_the_sidebar_of_the_portal_shows_the_link_in_the_three_languages(self):
		self.turn(True)
		setup.ensure_portal_menu()
		for lang, word in (("uk", "Мої сервери"), ("ru", "Мои серверы"), ("en", "My servers")):
			frappe.local.lang = lang
			self.addCleanup(setattr, frappe.local, "lang", "en")
			html = self.rendered(CUSTOMER)
			self.assertIn('href="/my-servers"', html, lang)
			self.assertIn(word, html, lang)
			self.assertIn("active", html)  # the page of the item is the active one

	def test_what_the_managers_did_with_the_item_is_not_undone_by_a_migration(self):
		self.turn(True)
		setup.ensure_portal_menu()
		settings = frappe.get_doc("Portal Settings")
		for row in settings.menu:
			if row.route == ROUTE:
				row.title, row.enabled = "Our servers", 0
		settings.save(ignore_permissions=True)

		setup.ensure_portal_menu()

		(row,) = self.row()
		self.assertEqual((row.title, row.enabled), ("Our servers", 0))
		self.assertEqual(self.items(CUSTOMER), [])

	def test_a_row_that_the_managers_removed_is_not_made_again_by_the_switch(self):
		self.turn(False)
		self.turn(True)  # no row yet (removed in setUp): the switch makes none

		self.assertEqual(self.row(), [])
		setup.ensure_portal_menu()  # only the migration makes it
		self.assertEqual(len(self.row()), 1)

	def test_a_custom_item_of_the_managers_with_the_route_is_respected(self):
		settings = frappe.get_doc("Portal Settings")
		settings.append("custom_menu", {"title": "Servers", "route": ROUTE, "enabled": 1})
		settings.save(ignore_permissions=True)

		setup.ensure_portal_menu()

		self.assertEqual(self.row(), [])  # not added to the standard menu: the managers have one already

	def test_the_hooks_make_the_item_at_the_install_and_the_migration(self):
		from fossdoc_shop import hooks

		self.assertIn("fossdoc_shop.setup.ensure_portal_menu", hooks.after_install)
		self.assertIn("fossdoc_shop.setup.ensure_portal_menu", hooks.after_migrate)


class TestThePageAndTheOrderLink(FrappeTestCase):
	def test_the_page_asks_for_the_portal_menu(self):
		from fossdoc_shop.templates.pages import my_servers

		frappe.set_user(CUSTOMER)
		self.addCleanup(frappe.set_user, "Administrator")
		make_user(CUSTOMER, ["Customer"])

		context = my_servers.get_context(frappe._dict())

		self.assertTrue(context.show_sidebar)

	def test_the_order_page_of_a_server_links_to_the_page(self):
		root = Path(frappe.get_app_path("fossdoc_shop"))
		html = (root / "templates" / "pages" / "order.html").read_text(encoding="utf-8")
		start = html.index('id="hosting-status"')
		block = html[start : html.index("hosting-end", start)]

		self.assertIn('id="hosting-my-servers" href="/my-servers"', block)
		self.assertIn('{{ _("Мої сервери") }}', block)
