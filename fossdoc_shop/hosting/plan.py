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

The orders of one server are a CHAIN: the plan of an order is built from the state AFTER the latest earlier paid order of
the server (the plan that order kept), and from the row of the server only when there is none, under a lock of the server
row, so that two orders paid one after the other (two tabs, a late webhook) add up and none overwrites the other. The host
runs of one server are served in the paid order (`servers.earlier_unfinished`).

The day of the month does not drift: the first paid day is the ANCHOR, and every end is the anchor day of its month, or the
last day of a shorter month (31 Jan, 28 Feb, 31 Mar...). Days are the days of the site time zone: the dates are stored in UTC
and shown and anchored in the zone of the site, so the day near midnight is the day the customer sees.

The plan is computed when the licence is made (at the payment) and is kept on the order (`hosting_seats_after`,
`hosting_paid_until`, `hosting_anchor_day`), so a second call gives the same answer and the history of a server needs no
recomputing.
"""

import calendar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import frappe
from dateutil.relativedelta import relativedelta

from fossdoc_shop.hosting import cart, store

NEW, RENEW, SEATS = "new", "renew", "seats"
MIN_SEATS = 2  # a server has at least two seats (the old site had max(users, 2))
MAX_SEATS = 1000  # the most seats of one server
MIN_LICENCE_DAYS = 2  # added seats are not sold when the licence of the server ends sooner than this
# the states of an order that was paid and is not given up: its plan counts for the orders after it
COUNTING = ("paid", "handing_over", "handed_over", "started", "failed", "unknown", "done")


@dataclass
class Plan:
	kind: str
	seats: int  # the seats of the server after the order
	paid_until: datetime  # the end of the paid period after the order (UTC, no zone)
	fallback: bool = False  # renew: counted from the payment, the server was unpaid for long
	anchor: int = 0  # the day of the month of every end (the first paid day)
	expires: datetime | None = None  # the end of the licence: paid_until + the buffer


# --- the days: UTC in the database, the zone of the site for the customer -----------------------------------------


def site_zone() -> str:
	"""The time zone of the site (System Settings)."""
	return frappe.utils.get_system_timezone() or "UTC"


def local(moment: datetime | None) -> datetime | None:
	"""A moment of the database (UTC, no zone) as the wall clock of the site (no zone): what the customer reads."""
	if moment is None:
		return None
	return moment.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(site_zone())).replace(tzinfo=None)


def utc(moment: datetime) -> datetime:
	"""The wall clock of the site (no zone) as a moment of the database (UTC, no zone)."""
	return moment.replace(tzinfo=ZoneInfo(site_zone())).astimezone(timezone.utc).replace(tzinfo=None)


def add_months(moment: datetime, months: int, anchor: int | None = None) -> datetime:
	"""`months` whole months later on the same clock: the day is the anchor day (the day of `moment` without one), or the last
	day of a shorter month."""
	day = anchor or moment.day
	first = moment.replace(day=1, microsecond=0) + relativedelta(months=int(months))
	return first.replace(day=min(day, calendar.monthrange(first.year, first.month)[1]))


def add_local_months(moment_utc: datetime, months: int, anchor: int | None = None) -> datetime:
	"""The same on the wall clock of the site, for a moment of the database."""
	return utc(add_months(local(moment_utc), months, anchor))


def anchor_of(moment_utc: datetime) -> int:
	return local(moment_utc).day


# --- the kind and the lines ---------------------------------------------------------------------------------------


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


# --- the state the plan starts from -------------------------------------------------------------------------------


def server_row(subdomain: str):
	"""The row of the server, read with a LOCKING read: after the lock of `lock_server` it is the latest committed state, not the
	snapshot that the transaction opened earlier (the database reads a snapshot for a plain SELECT)."""
	rows = frappe.db.sql(
		"SELECT seats, paid_until, valid_until, anchor_day FROM `tabHosted Domain` WHERE name = %s FOR UPDATE",
		(subdomain,),
		as_dict=True,
	)
	return rows[0] if rows else frappe._dict()


def lock_server(subdomain: str) -> None:
	"""A lock of the row of the server until the end of the transaction: the plans of two orders of one server are made one
	after the other."""
	frappe.db.sql("SELECT name FROM `tabHosted Domain` WHERE name = %s FOR UPDATE", (subdomain,))


def counted(doc) -> list:
	"""The other orders of the server that were paid, are not given up and kept a plan, the latest paid first. A LOCKING read:
	what a payment that overlaps this one has committed is seen even though this transaction began before it."""
	return frappe.db.sql(
		"SELECT name, hosting_seats_after, hosting_paid_until, hosting_anchor_day, hosting_paid_at FROM `tabSales Order`"
		" WHERE hosting_subdomain = %s AND name != %s AND docstatus < 2 AND hosting_state IN %s"
		" AND hosting_paid_at IS NOT NULL AND hosting_paid_until IS NOT NULL AND IFNULL(hosting_seats_after, 0) > 0"
		" ORDER BY hosting_paid_at DESC, creation DESC FOR UPDATE",
		(doc.get(cart.SUBDOMAIN), doc.get("name") or "", COUNTING),
		as_dict=True,
	)


def start_of(others: list, subdomain: str, buffer: int):
	"""(seats, paid_until, anchor) of the server before this order: what the latest earlier paid order of the server kept, or the
	row of the server when there is none; (0, None, 0) when nothing is known."""
	if others:
		row = others[0]
		anchor = row.hosting_anchor_day or anchor_of(row.hosting_paid_until)
		return int(row.hosting_seats_after), row.hosting_paid_until, anchor
	row = server_row(subdomain)
	paid = row.get("paid_until") or (
		add_local_months(row.valid_until, -buffer) if row.get("valid_until") else None
	)
	anchor = row.get("anchor_day") or (anchor_of(paid) if paid else 0)
	return int(row.get("seats") or 0), paid, anchor


def compute(doc, paid_at: datetime) -> Plan | None:
	"""The plan of an order paid at `paid_at` (UTC, no zone), or None when the order cannot be made into a licence: it is not
	a rental order of a kind that is known, a renewal does not pay for all the seats the server has by then, the added seats
	would get a licence that has ended, or a LATER order of the server is already planned (this one would have to go before it:
	the owner is told, the licence is `None`). A plan that the order already keeps is returned as it is.

	The order of the chain is the order in which the plans are made (the lock of the server): a payment that gets the lock after
	one with a later `paid_at` takes a moment one second after it, so that the host runs (in the order of `hosting_paid_at`) and the
	plans agree. That moment is written to the order here and kept by `handover.on_paid`."""
	kind = kind_of(doc)
	if not kind:
		return None
	anchor_kept = doc.get(cart.ANCHOR_DAY)
	if doc.get(cart.PAID_UNTIL) and doc.get(cart.SEATS_AFTER):
		paid_until = doc.get(cart.PAID_UNTIL)
		anchor = int(anchor_kept or anchor_of(paid_until))
		buffer = store.settings()["licence_buffer_months"]
		return Plan(
			kind,
			int(doc.get(cart.SEATS_AFTER)),
			paid_until,
			anchor=anchor,
			expires=add_local_months(paid_until, buffer, anchor),
		)
	from fossdoc_shop.hosting import state

	config = store.settings()
	months, buffer = config["rental_months"], config["licence_buffer_months"]
	paid_at = (paid_at or state.utcnow()).replace(microsecond=0)
	qty = rental_qty(doc)
	if kind == NEW:
		anchor = anchor_of(paid_at)
		paid_until = add_local_months(paid_at, months, anchor)
		return Plan(NEW, qty, paid_until, anchor=anchor, expires=add_local_months(paid_until, buffer, anchor))
	subdomain = doc.get(cart.SUBDOMAIN)
	lock_server(subdomain)
	others = counted(doc)
	latest = others[0].hosting_paid_at if others else None
	own = frappe.db.get_value("Sales Order", doc.get("name"), cart.PAID_AT) if doc.get("name") else None
	if own:
		if latest and latest > own:
			return None  # a later order is already planned: this one would have to go before it
		paid_at = max(paid_at, own)
	elif latest and paid_at <= latest:
		paid_at = latest + timedelta(seconds=1)  # the chain and the host runs follow the order of the plans
	if doc.get("name") and not own:
		frappe.db.set_value("Sales Order", doc.get("name"), cart.PAID_AT, paid_at, update_modified=False)
	have, base, anchor = start_of(others, subdomain, buffer)
	if kind == SEATS:
		if not base or have + qty > MAX_SEATS:
			return None
		expires = add_local_months(base, buffer, anchor)
		if expires <= paid_at:
			return None  # the licence has ended: a licence of added seats would be refused by the host
		return Plan(SEATS, have + qty, base, anchor=anchor, expires=expires)
	# renew: one more period from the old end of the paid period, whatever the day of the payment
	if not have or qty != have:
		return None  # the line does not pay for all the seats the server has by now
	if base is not None:
		end = add_local_months(base, months, anchor)
		expires = add_local_months(end, buffer, anchor)
		if expires > paid_at:
			return Plan(RENEW, have, end, anchor=anchor, expires=expires)
	anchor = anchor_of(paid_at)
	end = add_local_months(paid_at, months, anchor)
	return Plan(RENEW, have, end, fallback=True, anchor=anchor, expires=add_local_months(end, buffer, anchor))


def keep(order: str, plan: Plan) -> None:
	"""Write the plan to the order (control fields). Not committed here."""
	frappe.db.set_value(
		"Sales Order",
		order,
		{cart.SEATS_AFTER: plan.seats, cart.PAID_UNTIL: plan.paid_until, cart.ANCHOR_DAY: plan.anchor},
		update_modified=False,
	)
