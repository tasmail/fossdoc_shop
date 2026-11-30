"""The servers of an account (M5b): the list for the page "Мої сервери", the check that an account may change the
licence of a server, and the facts that a finished order writes to the server (seats, the end of the licence).

An account is the e-mail of the customer, as everywhere in the hosting (`Hosted Domain.account`). Every function that
takes a name takes the account with it: a server of another account is never returned, so there is nothing for a
page or an endpoint to leak. A customer may own any number of servers; each paid rental order of a new name is one.
"""

import frappe
from frappe import _

from fossdoc_shop.hosting import cart, reservation, store, validate

ACTIVE, SUSPENDED, REMOVED, CREATING, UPDATING = "active", "suspended", "removed", "creating", "updating"
# the states in which the host takes a new licence for a tenant (handover section 3)
ACCEPTS = (ACTIVE, SUSPENDED)
COLUMNS = ["name", "org_name", "account", "status", "first_order", "seats", "valid_until", "topup_order"]


def normal(account) -> str:
	"""The one way an account is compared: e-mail addresses are not case sensitive for the shop (the SQL does it so)."""
	return (account or "").strip().lower() if isinstance(account, str) else ""


def owned(subdomain: str, account: str):
	"""The server `subdomain` when it is a server of `account` (a name that was ordered and is the account's), else None.
	Nothing else about a name of another account is told."""
	if not normal(account) or not isinstance(subdomain, str) or not subdomain:
		return None
	row = frappe.db.get_value(store.DOCTYPE, subdomain, COLUMNS, as_dict=True)
	if (
		not row
		or normal(row.account) != normal(account)
		or row.status not in (reservation.ORDERED, reservation.TOMBSTONE)
	):
		return None
	return row


def base_state(row) -> str:
	"""What the server is, from the order that made it: creating until it is done, then active, suspended or removed."""
	first = (
		frappe.db.get_value("Sales Order", row.first_order, [cart.STATE, cart.INSTANCE], as_dict=True)
		if row.first_order
		else None
	)
	if not first or first[cart.STATE] != "done":
		return CREATING
	return {"suspended": SUSPENDED, "removed": REMOVED}.get(first[cart.INSTANCE] or "", ACTIVE)


def state_of(row) -> str:
	"""The word for the customer: the base state, or `updating` while a paid new licence is not finished."""
	base = base_state(row)
	return UPDATING if base in ACCEPTS and row.topup_order else base


def topup_problem(row) -> str | None:
	"""Why the licence of this server cannot be changed now (a word), None when it can: the server must be one that the
	host accepts (created and not removed) and no other new licence may be on its way."""
	if base_state(row) not in ACCEPTS:
		return "state"
	if row.topup_order:
		return "in_flight"
	return None


def problem_text(word: str) -> str:
	return {
		"state": _("Цей сервер зараз не можна змінити: він створюється або видалений."),
		"in_flight": _("Для цього сервера вже оплачено зміну ліцензії. Дочекайтеся листа про її оновлення."),
	}.get(word, _("Цей сервер зараз не можна змінити."))


def seats_of(order: str) -> int:
	"""The seats of the rental line of an order (the quantity of the line is the number of seats)."""
	rows = frappe.db.sql(
		"SELECT IFNULL(SUM(qty), 0) FROM `tabSales Order Item` WHERE parent = %s AND item_code = %s",
		(order, cart.RENTAL_ITEM),
	)
	return int(rows[0][0])


def licence_end(order: str):
	from fossdoc_shop.hosting import status

	return status.valid_until(order)


def rows_of(account: str) -> list:
	"""The servers of the account, the newest first; each with the facts the page shows."""
	if not normal(account):
		return []
	found = frappe.db.sql(
		"SELECT " + ", ".join(f"`{c}`" for c in COLUMNS) + " FROM `tabHosted Domain`"
		" WHERE LOWER(TRIM(account)) = %s AND status IN %s ORDER BY creation DESC LIMIT 200",
		(normal(account), (reservation.ORDERED, reservation.TOMBSTONE)),
		as_dict=True,
	)
	servers = []
	for row in found:
		row = frappe._dict(row)
		word = state_of(row)
		servers.append(
			{
				"subdomain": row.name,
				"address": f"https://{validate.derived_domain(row.name)}",
				"seats": row.seats if row.seats else (seats_of(row.first_order) if row.first_order else 0),
				"valid_until": row.valid_until or (licence_end(row.first_order) if row.first_order else None),
				"state": word,
				"can_change": topup_problem(row) is None,
			}
		)
	return servers


# --- what a finished order writes to the server -------------------------------------------------------------------


def backfill() -> int:
	"""The servers made before M5b have no seats and no end in their row: they are read from the first order once, here (the
	patch), so the page never parses a licence file. Returns how many were written."""
	count = 0
	for row in frappe.get_all(
		store.DOCTYPE,
		filters={
			"status": ["in", [reservation.ORDERED, reservation.TOMBSTONE]],
			"first_order": ["is", "set"],
		},
		fields=["name", "first_order", "seats", "valid_until"],
		limit_page_length=0,
	):
		if row.seats and row.valid_until:
			continue
		values = {}
		if not row.seats:
			values["seats"] = seats_of(row.first_order)
		if not row.valid_until and (end := licence_end(row.first_order)):
			values["valid_until"] = end
		if values:
			frappe.db.set_value(store.DOCTYPE, row.name, values, update_modified=False)
			count += 1
	return count


def record_done(order: str) -> None:
	"""The licence of the order is installed: the server has its seats and its end (after the success, never before),
	and a new licence on its way is no longer on its way. Not committed here."""
	subdomain = frappe.db.get_value("Sales Order", order, cart.SUBDOMAIN)
	if not subdomain:
		return
	values = {"seats": seats_of(order)}
	end = licence_end(order)
	if end:
		values["valid_until"] = end
	frappe.db.set_value(store.DOCTYPE, subdomain, values, update_modified=False)
	release_topup(order)


def claim_topup(order: str, subdomain: str) -> bool:
	"""Make the order the one new licence on the way for the server; False when another paid order holds it."""
	from fossdoc_shop.hosting import state

	frappe.db.sql(
		"UPDATE `tabHosted Domain` SET topup_order = %s WHERE name = %s"
		" AND (IFNULL(topup_order, '') = '' OR topup_order = %s)",
		(order, subdomain, order),
	)
	return state.changed() == 1 or frappe.db.get_value(store.DOCTYPE, subdomain, "topup_order") == order


def place_is_free(order: str, subdomain: str) -> bool:
	"""Whether the order could hold the one place for a new licence of the server (nothing is claimed)."""
	return frappe.db.get_value(store.DOCTYPE, subdomain, "topup_order") in (None, "", order)


def release_topup(order: str) -> None:
	frappe.db.sql("UPDATE `tabHosted Domain` SET topup_order = NULL WHERE topup_order = %s", (order,))
