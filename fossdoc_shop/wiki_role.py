"""The role "Wiki User" of Wiki 3 gives no desk access on the site of the shop.

Wiki 3 gives that role to every user: the patch of the migration from Wiki 2 (`assign_wiki_user_to_active_users`)
to every enabled one, Guest included, and the `after_insert` hook of Wiki to every new one. Frappe makes the role
with desk access when it syncs the DocTypes of Wiki, and sets the type of a user from the roles at every save: the
customers of the shop and Guest would become System Users, with the Desk and with the traceback of a failed request.

Wiki 2 has no such role, so once it gives no desk access the type of every user follows the other roles, as it did
before the migration: a customer stays a Website User and the staff keeps the Desk through its own roles.
"""

import frappe

ROLE = "Wiki User"


def keep_off_desk():
	"""Runs before a migration (`before_migrate`), so before the patch of Wiki and before the sync of its DocTypes,
	which leaves an existing role as it is. Saving the role also sets the type of the users who have it again
	(`Role.on_update`), which mends a site that was migrated without this."""
	if not wiki_3():
		return
	if not frappe.db.exists("Role", ROLE):
		frappe.get_doc({"doctype": "Role", "role_name": ROLE, "desk_access": 0}).insert(
			ignore_permissions=True
		)
	elif frappe.db.get_value("Role", ROLE, "desk_access"):
		frappe.get_doc("Role", ROLE).update({"desk_access": 0}).save(ignore_permissions=True)


def wiki_3() -> bool:
	"""Wiki 2 (the production bench of Frappe 15) is left alone."""
	if "wiki" not in frappe.get_installed_apps():
		return False
	import wiki

	return int(wiki.__version__.split(".")[0]) >= 3
