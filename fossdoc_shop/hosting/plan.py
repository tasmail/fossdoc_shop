"""What one payment of a rented server pays for (M6): one MONTH at a price per seat per month.

Every payment makes a NEW licence file. A server has two dates: `paid_until` (the end of what the customer paid for: the
only date he sees, "Оплачено до") and the end of the licence, which is `paid_until` plus a buffer of whole months, so that
a late payment never stops the server (the buffer is a setting and is never shown to the customer).

Three kinds of order:

- `new`: a new server. paid_until = the payment + the paid period; seats = the rental line.
- `renew` ("Продовжити на місяць"): the same seats for one more period, counted from the old paid_until whatever the
  day of the payment is. When that is already past the licence (the server was unpaid for long), the period is counted
  from the payment instead (`Plan.fallback`).
- `seats` ("Додати місця"): the rental line is the ADDED seats for one full period (no proration); paid_until does not
  change; the licence has the seats of the server plus the added ones. The next renewal charges all seats.

The plan is computed when the licence is made (at the payment) and is kept on the order (`hosting_seats_after`,
`hosting_paid_until`), so a second call gives the same answer and the history of a server needs no recomputing.
"""

from dataclasses import dataclass
from datetime import datetime

import frappe
from dateutil.relativedelta import relativedelta

from fossdoc_shop.hosting import cart, store

NEW, RENEW, SEATS = "new", "renew", "seats"
MIN_SEATS = 2  # a server has at least two seats (the old site had max(users, 2))


@dataclass
class Plan:
	kind: str
	seats: int  # the seats of the server after the order
	paid_until: datetime  # the end of the paid period after the order
	fallback: bool = False  # renew: counted from the payment, the server was unpaid for long


def add_months(moment: datetime, months: int) -> datetime:
	"""`months` whole months later; in a shorter month the last day of it (the same rule as the licence end)."""
	return moment.replace(microsecond=0) + relativedelta(months=int(months))


def kind_of(doc) -> str:
	"""`new`, `renew` or `seats`; empty when an update-licence order has no known kind."""
	if doc.get(cart.ACTION) == cart.UPDATE_LICENCE:
		return doc.get(cart.KIND) if doc.get(cart.KIND) in cart.KINDS else ""
	return NEW


def rental_qty(doc) -> int:
	return int(
		sum(
			int(row.get("qty") or 0)
			for row in doc.get("items") or []
			if row.get("item_code") == cart.RENTAL_ITEM
		)
	)


def server_row(subdomain: str):
	return (
		frappe.db.get_value(store.DOCTYPE, subdomain, ["seats", "paid_until", "valid_until"], as_dict=True)
		or frappe._dict()
	)


def server_paid_until(row, buffer: int):
	"""The paid end of the server: the stored one, or the end of the licence less the buffer for a server that has no
	paid end yet (made before M6)."""
	if row.get("paid_until"):
		return row.paid_until
	if row.get("valid_until"):
		return add_months(row.valid_until, -buffer)
	return None


def compute(doc, paid_at: datetime) -> Plan | None:
	"""The plan of an order paid at `paid_at` (UTC, no zone), or None when the order is not a rental order of a kind that
	is known. A plan that the order already keeps is returned as it is."""
	kind = kind_of(doc)
	if not kind:
		return None
	if doc.get(cart.PAID_UNTIL) and doc.get(cart.SEATS_AFTER):
		return Plan(kind, int(doc.get(cart.SEATS_AFTER)), doc.get(cart.PAID_UNTIL))
	config = store.settings()
	months, buffer = config["rental_months"], config["licence_buffer_months"]
	from fossdoc_shop.hosting import state

	paid_at = paid_at or state.utcnow()
	qty = rental_qty(doc)
	if kind == NEW:
		return Plan(NEW, qty, add_months(paid_at, months))
	row = server_row(doc.get(cart.SUBDOMAIN))
	have = int(row.get("seats") or 0)
	base = server_paid_until(row, buffer)
	if kind == SEATS:
		return Plan(SEATS, have + qty, base or add_months(paid_at, months))
	# renew: one more period from the old end of the paid period, whatever the day of the payment
	if base is not None:
		end = add_months(base, months)
		if add_months(end, buffer) > paid_at:
			return Plan(RENEW, have or qty, end)
	return Plan(RENEW, have or qty, add_months(paid_at, months), fallback=True)


def keep(order: str, plan: Plan) -> None:
	"""Write the plan to the order (control fields). Not committed here."""
	frappe.db.set_value(
		"Sales Order",
		order,
		{cart.SEATS_AFTER: plan.seats, cart.PAID_UNTIL: plan.paid_until},
		update_modified=False,
	)
