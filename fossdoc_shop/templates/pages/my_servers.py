"""Context of the page "Мої сервери" (/my-servers): the servers of the logged-in customer and nothing else.

The account is the session user and nothing in the request chooses it, so a customer cannot see the server of another
account; a guest is sent to the login page and sees nothing.
"""

import frappe
from frappe import _

from fossdoc_shop.hosting import cart, servers, store


def words() -> dict:
	"""The customer's words for the state of a server (Ukrainian source; ru and en by the translation files)."""
	return {
		servers.ACTIVE: _("Працює"),
		servers.SUSPENDED: _("Призупинено"),
		servers.REMOVED: _("Видалено"),
		servers.CREATING: _("Створюється"),
		servers.UPDATING: _("Оновлюється"),
	}


def kind_words() -> dict:
	return {
		"new": _("Новий сервер"),
		"renew": _("Продовження на місяць"),
		"seats": _("Додаткові місця"),
	}


def get_context(context):
	from fossdoc_shop import branding

	if frappe.session.user == "Guest":
		frappe.local.flags.redirect_location = "/login?redirect-to=/my-servers"
		raise frappe.Redirect
	context.no_cache = 1
	context.show_sidebar = True  # the left menu of the portal, as on the pages of the orders
	context.title = _("Мої сервери")
	rows = servers.rows_of(frappe.session.user) if store.settings()["enabled"] else []
	text = words()
	kinds = kind_words()
	context.servers = [
		{
			**row,
			"state_text": text.get(row["state"], ""),
			"orders": [{**order, "kind_text": kinds.get(order["kind"], "")} for order in row["orders"]],
		}
		for row in rows
	]
	context.rental_item = cart.RENTAL_ITEM
	brand = branding.brand()
	context.calculator_url = brand["calculator_url"]
	context.cart_url = brand["cart_url"]
	context.orders_url = brand["orders_url"]
	return context
