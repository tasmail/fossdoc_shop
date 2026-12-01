"""The data of a paid order for the letter of the payment and its PDF.

The templates ask `payment_order(doc)` for the sales order of a Payment Request: what was bought, for how much,
and who pays. Everything that a customer typed (the name, the address) is a plain text here: a template escapes it.
"""

import re

import frappe

from fossdoc_shop.hosting import cart, status, validate

SUBJECT_MARK = "Оплату замовлення"


def _lines(html: str | None) -> list[str]:
	"""The lines of an address that Frappe keeps as HTML with <br>."""
	text = re.sub(r"<br\s*/?>", "\n", html or "", flags=re.IGNORECASE)
	text = frappe.utils.strip_html_tags(text)
	return [line.strip() for line in text.split("\n") if line.strip()]


def payment_order(doc) -> dict | None:
	"""The sales order that a Payment Request pays, or None for a payment of anything else."""
	if doc.get("reference_doctype") != "Sales Order" or not doc.get("reference_name"):
		return None
	order = frappe.get_doc("Sales Order", doc.get("reference_name"))
	subdomain = order.get("hosting_subdomain") if cart.hosted(order) else None
	return {
		"name": order.name,
		"language": order.get("language") or frappe.local.lang,
		"date": order.get("transaction_date"),
		"currency": order.get("currency") or doc.get("currency"),
		"customer": order.get("customer_name") or order.get("customer"),
		"address": _lines(order.get("address_display")),
		# an order of a rented server: the letter tells that the server is being prepared (no licence goes to the customer)
		"hosting_address": f"https://{validate.derived_domain(subdomain)}" if subdomain else None,
		# the name was taken by someone else before the payment arrived: the letter asks for another one
		"hosting_name_lost": bool(subdomain) and order.get("hosting_state") == "name_lost",
		# a new licence (seats, term) of a server that exists: no server is being made
		"hosting_update": bool(subdomain) and order.get("hosting_action") == "update-licence",
		# what was paid, in the words of the gateway page ("FossDoc: сервер x.fossdoc.com, N місць, 1 міс.")
		"hosting_payment_text": status.payment_text(order) if subdomain else "",
		"hosting_paid_text": status.paid_text_of(order) if subdomain else "",
		"items": [
			{
				"name": row.get("item_name") or row.get("item_code"),
				"qty": row.get("qty"),
				"rate": row.get("rate"),
				"amount": row.get("amount"),
			}
			for row in order.get("items") or []
		],
		"total": order.get("grand_total"),
		"paid": doc.get("grand_total"),
		"paid_on": doc.get("modified") or frappe.utils.nowdate(),
		# "WayForPay-FossDoc" is a gateway of the site: the letter names the service
		"gateway": (doc.get("payment_gateway") or "").split("-")[0] or None,
	}
