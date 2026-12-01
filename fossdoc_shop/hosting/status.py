"""What the customer sees of the server on the page of his order (plan 5): preparing, active (the address and the end of
the licence), suspended, removed, or a name that has to be chosen again. It says nothing technical and never shows an
e-mail, a note of the owner or a failure: a hand-over that waits for the owner is still "preparing" for the customer.
The page of an order is opened only by the customer of the order (the rule of Webshop), and this block reads only
that order.
"""

import frappe
from frappe import _

from fossdoc_shop.hosting import cart, validate

PREPARING = "preparing"
UPDATING = "updating"
ACTIVE = "active"
SUSPENDED = "suspended"
REMOVED = "removed"
NAME_LOST = "name_lost"
REFUSED = "refused"
# the states of the order in which the customer is told that the server is being prepared
WAITING = ("paid", "handing_over", "handed_over", "started", "failed", "unknown")


def kind(state: str | None, instance: str | None) -> str | None:
	"""The word of the block for the state of the order, None when the block is not shown."""
	if state == "done":
		return {"suspended": SUSPENDED, "removed": REMOVED}.get(instance or "", ACTIVE)
	if state in WAITING:
		return PREPARING
	if state == "name_lost":
		return NAME_LOST
	if state == "refused":
		return REFUSED
	return None


def valid_until(order: str):
	"""The end of the licence of the order (the date the server works until), None when it has none."""
	from fossdoc_shop import licensing

	try:
		file = licensing.issued_file(order)
		if not file:
			return None
		content = frappe.get_doc("File", file).get_content()
		return licensing.expiry_of(content.encode("utf-8") if isinstance(content, str) else content)
	except Exception:  # noqa: BLE001 - a file that cannot be read must not break the page of the order: no end date
		frappe.log_error(title="The licence of the order could not be read", message=order)
		return None


def block(doc) -> dict | None:
	"""The data of the block for a loaded Sales Order, or None when the order is not a rented server."""
	if doc.get("doctype") != "Sales Order" or not cart.hosted(doc):
		return None
	word = kind(doc.get(cart.STATE), doc.get(cart.INSTANCE))
	if word is None:
		return None
	if doc.get(cart.ACTION) == cart.UPDATE_LICENCE and word == PREPARING:
		word = UPDATING  # the server runs already: only its licence is being changed
	data = {
		"kind": word,
		"address": f"https://{validate.derived_domain(doc.get(cart.SUBDOMAIN))}",
		"choose": word in (NAME_LOST, REFUSED),
		"valid_until": None,
	}
	if word in (ACTIVE, SUSPENDED):
		data["valid_until"] = valid_until(doc.name)
	data["text"] = text(word)
	return data


UNPAID = "unpaid"


def badge(word: str) -> tuple[str, str]:
	"""The plain status of the order of a server for the badge of the order page, with the colour of the pill: what the
	customer needs to know, not the word of ERPNext for goods ("To Deliver and Bill")."""
	return {
		UNPAID: (_("Очікує оплати"), "orange"),
		PREPARING: (_("Оплачено, сервер створюється"), "blue"),
		UPDATING: (_("Оплачено, ліцензія оновлюється"), "blue"),
		ACTIVE: (_("Сервер працює"), "green"),
		SUSPENDED: (_("Призупинено"), "orange"),
		REMOVED: (_("Видалено"), "darkgrey"),
		NAME_LOST: (_("Потрібна увага"), "orange"),
		REFUSED: (_("Потрібна увага"), "orange"),
	}[word]


def badge_of(doc) -> tuple[str, str] | None:
	"""The badge of a submitted order of a rented server (text, colour), None for any other document: their badge is the
	stock one. An order that is not paid yet is "awaiting payment"."""
	if doc.get("doctype") != "Sales Order" or doc.get("docstatus") != 1 or not cart.hosted(doc):
		return None
	word = kind(doc.get(cart.STATE), doc.get(cart.INSTANCE))
	if word is None:
		word = UNPAID if not doc.get(cart.STATE) else None
	if word is None:
		return None
	if doc.get(cart.ACTION) == cart.UPDATE_LICENCE and word == PREPARING:
		word = UPDATING
	return badge(word)


def item_title(row) -> str:
	"""The name of an item line of the portal for the customer: the name of the item and not its code. Only for the items of
	the shop (FD-*): the first line of the description when the name is the code itself; any other line keeps the code."""
	code = row.get("item_code") or ""
	if not code.startswith("FD-"):
		return code
	name = (row.get("item_name") or "").strip()
	if name and name != code:
		return name
	from frappe.utils import strip_html_tags

	text = strip_html_tags(row.get("description") or "").replace("\r", "")
	first = next((line.strip() for line in text.splitlines() if line.strip()), "")
	return first[:80] or code


def text(word: str) -> str:
	"""The customer's words for the block (Ukrainian source; ru and en by the translation files)."""
	return {
		UPDATING: _("Ліцензію вашого сервера оновлюємо; ви отримаєте лист, коли вона буде оновлена."),
		PREPARING: _("Сервер готується; ви отримаєте лист, коли він буде готовий."),
		ACTIVE: _("Працює"),
		SUSPENDED: _("Призупинено"),
		REMOVED: _("Видалено"),
		NAME_LOST: _(
			"Оплату отримано. Обрана вами адреса більше недоступна. Оберіть іншу на цій сторінці; доплачувати не потрібно."
		),
		REFUSED: _(
			"Оплату отримано. Ця адреса виявилась недоступною. Оберіть іншу на цій сторінці; доплачувати не потрібно."
		),
	}[word]
