"""The reservation of a tenant name (plan 3, "Uniqueness and reservation lifecycle"), as plain Python.

The storage sits behind `Store` (`store.FrappeStore` in production, a fake in the tests), so the decision is
tested without a site. What makes it safe against races:

- the row of a name is the unique key (its name is the subdomain): of two inserts of one new name one fails and
  the loser re-reads the row and decides again;
- an existing row is read with a row lock (FOR UPDATE) and `expires_at` is checked on the locked value, so two
  accounts that take over one expired row are serialised and the second finds the first one's live reservation;
- the limit per account is counted under a lock of the account, so two requests of one account cannot both pass.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

RESERVED = "reserved"
ORDERED = "ordered"
TOMBSTONE = "tombstone"
BLOCKED = "blocked"
STATUSES = (RESERVED, ORDERED, TOMBSTONE, BLOCKED)

DEFAULT_MINUTES = 30
DEFAULT_LIMIT = 2

# the kinds of an Outcome
DONE = "reserved"  # the name is held by the account until `expires_at`
TAKEN = "taken"  # another account holds it, or it is ordered, a tombstone or blocked: one answer for all
LIMIT = "limit"  # the account already holds the most live reservations


class Duplicate(Exception):
	"""The insert of a name found the row of another request (the unique key)."""


@dataclass(frozen=True)
class Outcome:
	kind: str
	expires_at: datetime | None = None


class Store:
	"""What `reserve` needs from the database. A row is a dict: name, status, expires_at, account, org_name,
	admin_email, customer, first_order."""

	def transaction(self, account: str):
		"""A context manager: takes the lock of the account, ends the transaction that was open (so the reads
		that follow see everything committed), and commits before the lock is released.

		IMPORTANT: `reserve()` COMMITS in the middle of the caller's transaction (and at its end). Call it only
		at the top level of a request (a whitelisted method), never from a document event (`before_validate`
		of a Sales Order, `on_paid`) or inside another unit of work: that would commit it half-done. The
		checks of later steps (choose_name, the order hooks) must use another path."""
		raise NotImplementedError

	def lock_row(self, name: str) -> dict | None:
		"""The row of the name read with a row lock (FOR UPDATE), or None."""
		raise NotImplementedError

	def live_count(self, account: str, now: datetime, exclude: str) -> int:
		"""The reserved rows of the account with `expires_at` after `now`, not counting the row `exclude`."""
		raise NotImplementedError

	def insert(self, row: dict) -> None:
		"""Insert a new row; raise `Duplicate` when the name exists."""
		raise NotImplementedError

	def update(self, name: str, values: dict) -> None:
		raise NotImplementedError


def reserve(
	store: Store,
	*,
	account: str,
	subdomain: str,
	org_name: str,
	admin_email: str,
	now: datetime,
	minutes: int = DEFAULT_MINUTES,
	limit: int = DEFAULT_LIMIT,
) -> Outcome:
	"""Claim, renew or (when expired) take over the name for the account. The values are already validated."""
	expires_at = now + timedelta(minutes=minutes)
	fields = {"account": account, "org_name": org_name, "admin_email": admin_email, "expires_at": expires_at}
	with store.transaction(account):
		for _attempt in range(2):
			row = store.lock_row(subdomain)
			if row is None:
				if store.live_count(account, now, subdomain) >= limit:
					return Outcome(LIMIT)
				try:
					store.insert({"name": subdomain, "status": RESERVED, **fields})
				except Duplicate:
					continue  # another request inserted it first: decide again on its row
				return Outcome(DONE, expires_at)
			if row["status"] != RESERVED:
				return Outcome(TAKEN)
			live = row["expires_at"] is not None and row["expires_at"] > now
			if row["account"] == account and live:
				store.update(subdomain, fields)  # renewed while the cart is open; already counted
				return Outcome(DONE, expires_at)
			if row["account"] != account and live:
				return Outcome(TAKEN)
			# an EXPIRED reservation, the account's own or another's: it is not counted any more, so taking it
			# (again) is a new reservation and the limit applies; decided on the locked row
			if store.live_count(account, now, subdomain) >= limit:
				return Outcome(LIMIT)
			own = row["account"] == account
			store.update(subdomain, fields if own else {**fields, "customer": None, "first_order": None})
			return Outcome(DONE, expires_at)
	return Outcome(TAKEN)


def claim_for_order(
	store: Store,
	*,
	account: str,
	subdomain: str,
	order: str,
	customer: str | None,
	org_name: str,
	admin_email: str,
	now: datetime,
) -> Outcome:
	"""The name that a customer picks AFTER the payment (the first one was lost or refused): the new row is `ordered` at
	once for the paid order, with no limit of live reservations (nothing is reserved, the money is already paid).
	A free name, an expired reservation and a reservation of the account itself are taken; a name that another
	order holds, a tombstone and a blocked name are not. The order that already holds the name gets it again (a
	second press). Like `reserve`, it commits in the middle: call it only at the top level of a request."""
	fields = {
		"status": ORDERED,
		"first_order": order,
		"customer": customer,
		"account": account or None,
		"org_name": org_name,
		"admin_email": admin_email,
		"expires_at": None,
	}
	with store.transaction(account or order):
		for _attempt in range(2):
			row = store.lock_row(subdomain)
			if row is None:
				try:
					store.insert({"name": subdomain, **fields})
				except Duplicate:
					continue
				return Outcome(DONE)
			if row["status"] in (ORDERED, TOMBSTONE) and row.get("first_order") == order:
				return Outcome(DONE)
			if row["status"] != RESERVED:
				return Outcome(TAKEN)
			live = row["expires_at"] is not None and row["expires_at"] > now
			if live and row["account"] != account:
				return Outcome(TAKEN)
			store.update(subdomain, fields)
			return Outcome(DONE)
	return Outcome(TAKEN)
