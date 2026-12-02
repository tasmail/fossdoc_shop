"""Context of the order page (/orders/<name>, /invoices/<name>, /quotations/<name>).

The page template is the copy of the one of Webshop (see order.html). The stock context of Webshop is built first and
this module only adds what the Pay button needs: the unpaid remainder and, when the payment of the order is already in
progress, its state (payment_state.py), which replaces the button with a notice.
"""

from decimal import ROUND_HALF_UP, Decimal

from fossdoc_shop.payment_state import UNPAYABLE

# The documents whose unpaid remainder ERPNext computes in get_amount() of the Payment Request.
ORDERS = ("Sales Order", "Purchase Order")
INVOICES = ("Sales Invoice", "Purchase Invoice")


def _number(value):
	return float(value or 0)


def _round_half_up(value, precision):
	"""The rounding of flt() of Frappe (half up on the decimal text of the number), without importing Frappe."""
	return float(Decimal(repr(float(value))).quantize(Decimal(1).scaleb(-precision), rounding=ROUND_HALF_UP))


def unpaid_amount(doc, precision=2):
	"""What a customer still has to pay for the document, in the currency of the document; 0 when nothing.

	It follows get_amount() of erpnext/accounts/doctype/payment_request/payment_request.py (version-15), which is
	what the Payment Request charges: for an order (rounded_total or grand_total) less the advance paid, for an
	invoice the outstanding amount. A draft, a cancelled document and a document of any other type (a Quotation
	cannot be paid at all) have no remainder, so the button is not shown for them. An order that is closed or on hold has none
	either (an old renewal that a later payment made stale).
	"""
	if getattr(doc, "docstatus", None) != 1 or getattr(doc, "status", None) in UNPAYABLE:
		return 0
	doctype = getattr(doc, "doctype", None)
	other_currency = getattr(doc, "party_account_currency", None) != getattr(doc, "currency", None)
	rate = _number(getattr(doc, "conversion_rate", None)) or 1

	if doctype in ORDERS:
		advance = _number(getattr(doc, "advance_paid", None))
		if other_currency:
			advance = advance / rate
		total = _number(getattr(doc, "rounded_total", None)) or _number(getattr(doc, "grand_total", None))
		amount = total - advance
	elif doctype in INVOICES:
		amount = _number(getattr(doc, "outstanding_amount", None))
		if other_currency:
			amount = amount / rate
	else:
		return 0
	return _round_half_up(amount, precision) if amount > 0 else 0


def is_closed_renewal(doc, is_paid, hosted) -> bool:
	"""An old link of a letter: a rented server's order that is closed or on hold and was never paid is no longer the one to pay (a paid
	order keeps its green Paid pill)."""
	return doc.doctype == "Sales Order" and doc.get("status") in UNPAYABLE and hosted and not is_paid


def get_context(context):
	from erpnext.accounts.utils import get_currency_precision
	from frappe.utils import fmt_money
	from webshop.templates.pages.order import get_context as stock_get_context

	from fossdoc_shop import payment_state

	stock_get_context(context)

	doc = context.doc
	context.pay_amount = unpaid_amount(doc, get_currency_precision())
	context.pay_amount_formatted = (
		fmt_money(context.pay_amount, currency=doc.currency) if context.pay_amount else ""
	)
	# a payment that is in progress is not started again: the button gives way to a notice
	context.pay_state = None
	context.pay_recent = False
	if context.pay_amount and doc.doctype in payment_state.DOCTYPES:
		# the same account and amount as the wrapper (overrides.make_payment_request), so both agree on the state
		account = payment_state.gateway_account(doc.company)
		state = payment_state.state_of(doc.doctype, doc.name, context.pay_amount, account.get("name")) or {}
		context.pay_state = state.get("state")
		context.pay_recent = bool(state.get("recent"))
	# the status of a paid order does not say it ("To Deliver and Bill"); the status of an invoice does
	context.is_paid = bool(
		doc.doctype == "Sales Order"
		and doc.docstatus == 1
		and not context.pay_amount
		and _number(doc.advance_paid) > 0
	)
	# the server of a rental: the address and the state in the words of the customer (hosting/status.py)
	from fossdoc_shop.hosting import cart, status

	context.order_closed = is_closed_renewal(doc, context.is_paid, cart.hosted(doc))
	context.hosting = status.block(doc)
	context.badge = status.badge_of(doc)  # the plain status of a rented server; None for any other document
	for row in doc.get("items") or []:
		row.customer_title = status.item_title(row)  # the name of the item, not the code of the shop
