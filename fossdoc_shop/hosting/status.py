"""What the customer sees of the server on the page of his order (plan 5): preparing, active (the address and the end of
the licence), suspended, removed, or a name that has to be chosen again. It says nothing technical and never shows an
e-mail, a note of the owner or a failure: a hand-over that waits for the owner is still "preparing" for the customer.
The page of an order is opened only by the customer of the order (the rule of Webshop), and this block reads only
that order.
"""

import frappe
from frappe import _

from fossdoc_shop.hosting import cart, validate
from fossdoc_shop.hosting import plan as plans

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
		"paid_until": None,
		"paid_text": "",
	}
	if doc.get(cart.PAID_UNTIL):
		# the end of what was paid for (the licence ends later, by the buffer: that date is not the customer's)
		data["paid_until"] = plans.local(doc.get(cart.PAID_UNTIL))
		data["paid_text"] = paid_text_of(doc)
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


def paid_text(order, plan) -> str:
	"""What the order paid for, in the words of the customer: "Оплата за місяць: N місць, до dd.mm.yyyy" (a renewal, or
	added seats, say so). The end of the licence is never said, only the end of the paid period."""
	from fossdoc_shop.hosting import store

	months = store.settings()["rental_months"]
	date = plans.local(plan.paid_until).strftime("%d.%m.%Y")  # the day of the site, as the customer reads it
	paid = plans.rental_qty(order)
	if plan.kind == plans.SEATS:
		return (
			_("Додаткові місця: {0}, оплата за місяць; оплачено до {1}").format(paid, date)
			if months == 1
			else _("Додаткові місця: {0}, оплата за {2} міс.; оплачено до {1}").format(paid, date, months)
		)
	if plan.kind == plans.RENEW:
		return (
			_("Продовження на місяць: {0} місць, до {1}").format(plan.seats, date)
			if months == 1
			else _("Продовження на {2} міс.: {0} місць, до {1}").format(plan.seats, date, months)
		)
	return (
		_("Оплата за місяць: {0} місць, до {1}").format(plan.seats, date)
		if months == 1
		else _("Оплата за {2} міс.: {0} місць, до {1}").format(plan.seats, date, months)
	)


def paid_text_of(doc) -> str:
	"""`paid_text` of the order from what it kept (empty while it kept nothing: an order that is not paid yet)."""
	if not doc.get(cart.PAID_UNTIL):
		return ""
	return paid_text(
		doc,
		plans.Plan(
			plans.kind_of(doc) or plans.NEW,
			int(doc.get(cart.SEATS_AFTER) or 0),
			doc.get(cart.PAID_UNTIL),
		),
	)


def payment_text(doc) -> str:
	"""The words of the payment for the gateway and the letter: "FossDoc: сервер <name>.fossdoc.com, N місць, 1 міс."
	(a renewal: "..., продовження на місяць"; added seats: "..., додаткові місця: N"). Empty for an order that is not a rented
	server."""
	from fossdoc_shop.hosting import store

	subdomain = doc.get(cart.SUBDOMAIN)
	if not subdomain or not cart.hosted(doc):
		return ""
	months = store.settings()["rental_months"]
	domain = validate.derived_domain(subdomain)
	qty = plans.rental_qty(doc)
	kind = plans.kind_of(doc)
	if kind == plans.SEATS:
		return _("FossDoc: сервер {0}, додаткові місця: {1}").format(domain, qty)
	if kind == plans.RENEW:
		return _("FossDoc: сервер {0}, {1} місць, продовження на місяць").format(domain, qty)
	return _("FossDoc: сервер {0}, {1} місць, {2} міс.").format(domain, qty, months)


def item_title(row) -> str:
	"""The name of an item line of the portal for the customer: the name of the item and not its code. Only for the items of
	the shop (FD-*): the first line of the description when the name is the code itself; any other line keeps the code."""
	code = row.get("item_code") or ""
	if not code.startswith("FD-"):
		return code
	if code == cart.LATE_FEE_ITEM:
		# the fee of a late payment is a line the customer reads in his language
		return _(row.get("item_name") or code)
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
