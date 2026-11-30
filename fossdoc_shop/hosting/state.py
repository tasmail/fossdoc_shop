"""The guarded updates of the hand-over: every change of `hosting_state`, of the ready-mail state and of the row of a
name is one UPDATE whose WHERE clause holds the state it expects, and the caller learns from the number of changed rows
whether it was the one that moved. That is what makes two runners (the hook and the retry job), two payments and a
late result safe: of two callers one changes the row, the other changes nothing and stops.

The writes are database updates and not saves of the document (the hosting fields are frozen against a save once a
Payment Request exists, and a save would also touch `modified`). Nothing in this module commits: the caller decides.
"""

from datetime import datetime, timedelta

import frappe
from frappe.utils import now_datetime

from fossdoc_shop.hosting import cart

HANDOVER_LEASE_MINUTES = 10  # the time a runner owns an order before another may take it
READY_LEASE_MINUTES = 10  # the time a ready mail may stay in `sending` before it is called failed
ORDER = "tabSales Order"


def now() -> datetime:
	return now_datetime()


def utcnow() -> datetime:
	"""The moment as UTC without a zone: what `hosting_paid_at` holds and what the licence counts from."""
	from datetime import timezone

	return datetime.now(timezone.utc).replace(tzinfo=None)


def changed() -> int:
	"""The rows that the last UPDATE of this connection changed."""
	return int(frappe.db.sql("SELECT ROW_COUNT()")[0][0])


def lease_end(minutes: int, at: datetime | None = None) -> datetime:
	return (at or now()) + timedelta(minutes=minutes)


def move(
	order: str,
	to: str,
	from_states: tuple[str, ...],
	*,
	attempt: int | None = None,
	values: dict | None = None,
) -> bool:
	"""`hosting_state` goes `from_states` -> `to` (and `values`, a dict of control fields, are written with it).
	With `attempt` the move holds only for that attempt: a late result of an older one changes nothing. True when it
	moved. The lease is cleared unless `values` sets it."""
	columns = {"hosting_state": to, cart.LEASE: None, **(values or {})}
	assert set(columns) <= {"hosting_state", cart.SUBDOMAIN, *cart.CONTROL_FIELDS}, (
		columns
	)  # the names are code, never input
	assignments = ", ".join(f"`{name}` = %({name})s" for name in columns)
	where = " AND ".join(
		[
			"name = %(order)s",
			"IFNULL(hosting_state, '') IN %(from_states)s",
			*(["IFNULL(hosting_attempt, 0) = %(attempt)s"] if attempt is not None else []),
		]
	)
	frappe.db.sql(
		f"UPDATE `{ORDER}` SET {assignments} WHERE {where}",
		{**columns, "order": order, "from_states": tuple(from_states), "attempt": attempt},
	)
	return changed() == 1


def claim(order: str, at: datetime | None = None) -> int | None:
	"""The compare-and-set of the plan (4.2): `paid` -> `handing_over` with a lease, or a `handing_over` whose lease
	has run out (the runner died) -> `handing_over` again with the attempt number one higher, so that what the dead
	runner might still report is old. Returns the attempt number of the claim, None when another runner has the order.
	Committed at once, so that the other runner (another connection) sees it."""
	at = at or now()
	# The order of the SET list matters: MariaDB applies the assignments from left to right and a later one sees the
	# value that an earlier one wrote. `hosting_attempt` is computed first, while `hosting_state` still holds the state
	# that the order was found in (`handing_over` means a dead lease); after `hosting_state = 'handing_over'` the test
	# would be true for every claim and the attempt would grow on each one.
	frappe.db.sql(
		f"""UPDATE `{ORDER}` SET
			hosting_attempt = IF(hosting_state = 'handing_over', IFNULL(hosting_attempt, 0) + 1, IFNULL(hosting_attempt, 0)),
			hosting_state = 'handing_over',
			hosting_lease_until = %(lease)s
		WHERE name = %(order)s
			AND (IFNULL(hosting_state, '') = 'paid'
				OR (hosting_state = 'handing_over' AND hosting_lease_until < %(at)s))""",
		{"lease": lease_end(HANDOVER_LEASE_MINUTES, at), "order": order, "at": at},
	)
	if changed() != 1:
		return None
	attempt = int(frappe.db.get_value("Sales Order", order, cart.ATTEMPT) or 0)
	frappe.db.commit()
	return attempt


def ready_move(order: str, from_states: tuple[str, ...], to: str, until: datetime | None = None) -> bool:
	"""The state of the ready mail, guarded the same way (an empty value is `none`)."""
	frappe.db.sql(
		f"UPDATE `{ORDER}` SET hosting_ready_state = %s, hosting_ready_until = %s"
		" WHERE name = %s AND IFNULL(hosting_ready_state, '') IN %s",
		(to, until, order, tuple(from_states)),
	)
	return changed() == 1


def comment(order: str, text: str) -> None:
	"""A note on the order for the owner; it holds no address and no file content."""
	frappe.get_doc("Sales Order", order).add_comment("Comment", text)
