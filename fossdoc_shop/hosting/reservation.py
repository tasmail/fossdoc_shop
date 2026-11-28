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
		that follow see everything committed), and commits before the lock is released."""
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
			if row["account"] == account:
				store.update(subdomain, fields)  # renewed while the cart is open; not counted twice
				return Outcome(DONE, expires_at)
			if row["expires_at"] is not None and row["expires_at"] > now:
				return Outcome(TAKEN)
			# an expired reservation of another account: lazy capture, decided on the locked row
			if store.live_count(account, now, subdomain) >= limit:
				return Outcome(LIMIT)
			store.update(subdomain, {**fields, "customer": None, "first_order": None})
			return Outcome(DONE, expires_at)
	return Outcome(TAKEN)
