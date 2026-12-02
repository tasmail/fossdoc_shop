"""The servers of an account (M5b): the list for the page "Мої сервери", the check that an account may change the
licence of a server, and the facts that a finished order writes to the server (seats, the end of the licence).

An account is the e-mail of the customer, as everywhere in the hosting (`Hosted Domain.account`). Every function that
takes a name takes the account with it: a server of another account is never returned, so there is nothing for a
page or an endpoint to leak. A customer may own any number of servers; each paid rental order of a new name is one.
"""

from datetime import datetime, timedelta

import frappe
from frappe import _

from fossdoc_shop.hosting import cart, plan, reservation, store, validate

ACTIVE, SUSPENDED, REMOVED, CREATING, UPDATING = "active", "suspended", "removed", "creating", "updating"
# the states in which the host takes a new licence for a tenant (handover section 3)
ACCEPTS = (ACTIVE, SUSPENDED)
COLUMNS = [
	"name",
	"org_name",
	"account",
	"status",
	"first_order",
	"seats",
	"valid_until",
	"paid_until",
	"topup_order",
]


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
		"seats": _("Кількість місць: на сервері має бути не менше двох."),
		"renew_seats": _("Продовження оплачується за всі поточні місця сервера."),
		"max_seats": _("Максимальна кількість місць на сервері: {0}.").format(plan.MAX_SEATS),
		"renew_first": _("Спочатку продовжіть оплату: додати місця можна, коли сервер оплачено."),
		"earlier": _("Попередня оплата цього сервера ще не завершена."),
	}.get(word, _("Цей сервер зараз не можна змінити."))


def licence_ends_soon(row) -> bool:
	"""True when the licence of the server has ended or ends within `plan.MIN_LICENCE_DAYS`: added seats are then not sold (the
	host refuses a licence that has ended), the customer renews first."""
	from fossdoc_shop.hosting import state

	return bool(row.valid_until) and row.valid_until <= state.utcnow() + timedelta(days=plan.MIN_LICENCE_DAYS)


def kind_problem(row, kind: str, qty: int) -> str | None:
	"""Why an order of this kind and this quantity of the rental line cannot be made for the server (a word), None when
	it can: a renewal pays for ALL the seats the server has now (and is always allowed); added seats are at least one, the
	server keeps at least two and at most `plan.MAX_SEATS`, and they are not sold while the licence of the server has ended or
	ends within two days."""
	if kind == plan.RENEW:
		return None if row.seats and qty == int(row.seats) else "renew_seats"
	if kind == plan.SEATS:
		if qty < 1 or int(row.seats or 0) + qty < plan.MIN_SEATS:
			return "seats"
		if int(row.seats or 0) + qty > plan.MAX_SEATS:
			return "max_seats"
		return "renew_first" if licence_ends_soon(row) else None
	return "state"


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


def price() -> tuple[float | None, str | None]:
	"""The price of one seat for one month and its currency, from the price list of the shop; None when there is none."""
	price_list = frappe.db.get_single_value("Webshop Settings", "price_list")
	filters = {
		"item_code": cart.RENTAL_ITEM,
		"selling": 1,
		**({"price_list": price_list} if price_list else {}),
	}
	found = frappe.get_all(
		"Item Price",
		filters=filters,
		fields=["price_list_rate", "currency"],
		order_by="modified desc",
		limit_page_length=1,
	)
	return (float(found[0].price_list_rate), found[0].currency) if found else (None, None)


KIND_NEW, KIND_RENEW, KIND_SEATS = plan.NEW, plan.RENEW, plan.SEATS


def orders_of(subdomain: str) -> list:
	"""Every order of the server that was paid (a new server, a month, added seats), the oldest first: the history of the
	page. The seats and the paid end are the ones that the order kept, nothing is recomputed."""
	rows = frappe.get_all(
		"Sales Order",
		filters={"hosting_subdomain": subdomain, "docstatus": ["<", 2], cart.STATE: ["is", "set"]},
		fields=[
			"name",
			cart.ACTION,
			cart.KIND,
			cart.PAID_AT,
			cart.SEATS_AFTER,
			cart.PAID_UNTIL,
			"grand_total",
			"currency",
		],
		order_by=f"{cart.PAID_AT} asc, creation asc",
		limit_page_length=500,
	)
	return [
		{
			"order": row.name,
			"kind": row[cart.KIND]
			if row[cart.ACTION] == cart.UPDATE_LICENCE and row[cart.KIND]
			else KIND_NEW,
			"date": plan.local(row[cart.PAID_AT]).date() if row[cart.PAID_AT] else None,
			"seats": row[cart.SEATS_AFTER] or seats_of(row.name),
			"amount": row.grand_total,
			"currency": row.currency,
			"paid_until": plan.local(row[cart.PAID_UNTIL]),
		}
		for row in rows
	]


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
	rate, currency = price()
	servers = []
	for row in found:
		row = frappe._dict(row)
		word = state_of(row)
		seats = int(row.seats or 0) or (seats_of(row.first_order) if row.first_order else 0)
		servers.append(
			{
				"subdomain": row.name,
				"address": f"https://{validate.derived_domain(row.name)}",
				"seats": seats,
				"paid_until": plan.local(row.paid_until),  # the day of the site, as the customer reads it
				"state": word,
				"can_change": topup_problem(row) is None,
				"can_add_seats": topup_problem(row) is None and not licence_ends_soon(row),
				"price": rate,
				"currency": currency,
				"renew_amount": round(rate * seats, 2) if rate else None,
				"orders": orders_of(row.name),
			}
		)
	return servers


# --- what a finished order writes to the server -------------------------------------------------------------------


def backfill() -> int:
	"""The servers made before M5b/M6 have no seats and no paid end in their row, and their orders keep no plan: they are read
	once here (the patch), so the page never parses a licence file. The paid end of a server is the end of its licence less
	the buffer (the licence of an older server was made for the whole term, which is all that is known); the same for each
	of its orders. Returns how many rows were written."""
	cart.ensure_fields()  # the fields that the plan is written into exist (the patches run before the hook that makes them)
	buffer = store.settings()["licence_buffer_months"]
	count = 0
	for row in frappe.get_all(
		store.DOCTYPE,
		filters={
			"status": ["in", [reservation.ORDERED, reservation.TOMBSTONE]],
			"first_order": ["is", "set"],
		},
		fields=["name", "first_order", "seats", "valid_until", "paid_until", "anchor_day"],
		limit_page_length=0,
	):
		for order in frappe.get_all(
			"Sales Order",
			filters={
				"hosting_subdomain": row.name,
				"docstatus": ["<", 2],
				cart.STATE: "done",
				cart.PAID_UNTIL: ["is", "not set"],
			},
			pluck="name",
		):
			end = licence_end(order)
			if end:
				paid = plan.add_local_months(end, -buffer)
				frappe.db.set_value(
					"Sales Order",
					order,
					{
						cart.PAID_UNTIL: paid,
						cart.SEATS_AFTER: seats_of(order),
						cart.ANCHOR_DAY: plan.anchor_of(paid),
					},
					update_modified=False,
				)
		values = {}
		if not row.seats:
			values["seats"] = seats_of(row.first_order)
		valid = row.valid_until or licence_end(row.first_order)
		if not row.valid_until and valid:
			values["valid_until"] = valid
		if not row.paid_until and valid:
			values["paid_until"] = plan.add_local_months(valid, -buffer)
			values["anchor_day"] = plan.anchor_of(values["paid_until"])
		if values:
			frappe.db.set_value(store.DOCTYPE, row.name, values, update_modified=False)
			count += 1
	return count


def seed_tail() -> int:
	"""The chain of a server that has a planned and not finished order (made by the build of this change before the tail existed)
	starts from that order: the tail is its plan, so the next renewal does not repeat its month. A server whose planned orders are
	all finished keeps no tail (the applied row is the base). Returns how many tails were written."""
	count = 0
	for row in frappe.get_all(
		store.DOCTYPE,
		filters={
			"status": ["in", [reservation.ORDERED, reservation.TOMBSTONE]],
			"plan_order": ["is", "not set"],
		},
		fields=["name"],
		limit_page_length=0,
	):
		latest = frappe.db.sql(
			"SELECT name, hosting_state, hosting_seats_after, hosting_paid_until, hosting_anchor_day, hosting_paid_at"
			" FROM `tabSales Order` WHERE hosting_subdomain = %s AND docstatus < 2 AND hosting_state IN %s"
			" AND hosting_paid_at IS NOT NULL AND hosting_paid_until IS NOT NULL AND IFNULL(hosting_seats_after, 0) > 0"
			" ORDER BY hosting_paid_at DESC, creation DESC LIMIT 1",
			(row.name, (*UNFINISHED, "done")),
			as_dict=True,
		)
		if not latest or latest[0].hosting_state not in UNFINISHED:
			continue
		order = latest[0]
		frappe.db.set_value(
			store.DOCTYPE,
			row.name,
			{
				"plan_order": order.name,
				"plan_seats": order.hosting_seats_after,
				"plan_paid_until": order.hosting_paid_until,
				"plan_anchor_day": order.hosting_anchor_day or plan.anchor_of(order.hosting_paid_until),
				"plan_paid_at": order.hosting_paid_at,
			},
			update_modified=False,
		)
		count += 1
	return count


def record_done(order: str) -> None:
	"""The licence of the order is installed: the server has its seats, its paid end and the end of its licence (after the
	success, never before), and a new licence on its way is no longer on its way. Not committed here."""
	subdomain = frappe.db.get_value("Sales Order", order, cart.SUBDOMAIN)
	if not subdomain:
		return
	kept = frappe.db.get_value(
		"Sales Order", order, [cart.SEATS_AFTER, cart.PAID_UNTIL, cart.ANCHOR_DAY], as_dict=True
	)
	values = {}
	if kept[cart.SEATS_AFTER]:
		values["seats"] = int(kept[cart.SEATS_AFTER])
	elif frappe.db.get_value("Sales Order", order, cart.ACTION) != cart.UPDATE_LICENCE:
		values["seats"] = seats_of(
			order
		)  # a new server that kept no plan (marked by the owner): its line is its seats
	# an update that kept no plan (marked by the owner after `unknown`) writes no seats: its line may be only the added ones
	if kept[cart.PAID_UNTIL]:
		values["paid_until"] = kept[cart.PAID_UNTIL]
		values["anchor_day"] = kept[cart.ANCHOR_DAY] or plan.anchor_of(kept[cart.PAID_UNTIL])
	end = licence_end(order)
	if end:
		values["valid_until"] = end
	frappe.db.set_value(store.DOCTYPE, subdomain, values, update_modified=False)
	release_topup(order)


def claim_topup(order: str, subdomain: str) -> bool:
	"""Make the order the one that is "on the way" for the server when none is (the place that the creation of the next order
	looks at: one payment in flight at a time). A second order that was paid at once does not fail: it waits for the first
	(`earlier_unfinished`) and its plan is built after the first. Always True."""
	from fossdoc_shop.hosting import state

	frappe.db.sql(
		"UPDATE `tabHosted Domain` SET topup_order = %s WHERE name = %s AND IFNULL(topup_order, '') = ''",
		(order, subdomain),
	)
	state.changed()
	return True


def in_flight_other(order: str) -> bool:
	"""True when another paid order of the same server is not finished: a second payment of the server is not started then."""
	subdomain = frappe.db.get_value("Sales Order", order, cart.SUBDOMAIN)
	if not subdomain or frappe.db.get_value("Sales Order", order, cart.ACTION) != cart.UPDATE_LICENCE:
		return False
	return bool(unfinished_orders(subdomain, exclude=order))


def place_is_free(order: str, subdomain: str) -> bool:
	"""Whether the order could hold the one place for a new licence of the server (nothing is claimed)."""
	return frappe.db.get_value(store.DOCTYPE, subdomain, "topup_order") in (None, "", order)


def release_topup(order: str) -> None:
	"""The order is done (or given up): the place goes to the oldest paid order of the server that is not finished, if any."""
	subdomain = frappe.db.get_value("Sales Order", order, cart.SUBDOMAIN)
	if not subdomain:
		return
	# by the primary key: no other server (and no other customer's row) is locked
	frappe.db.sql(
		"UPDATE `tabHosted Domain` SET topup_order = NULL WHERE name = %s AND topup_order = %s",
		(subdomain, order),
	)
	waiting = unfinished_orders(subdomain, exclude=order)
	if waiting:
		frappe.db.set_value(store.DOCTYPE, subdomain, "topup_order", waiting[0], update_modified=False)


UNFINISHED = ("paid", "handing_over", "handed_over", "started", "failed", "unknown")


def unfinished_orders(subdomain: str, exclude: str = "") -> list[str]:
	"""The paid orders of the server that are not finished (done or given up), the oldest paid first."""
	return frappe.db.sql(
		"SELECT name FROM `tabSales Order` WHERE hosting_subdomain = %s AND name != %s AND docstatus < 2"
		" AND hosting_state IN %s AND hosting_action = %s ORDER BY hosting_paid_at ASC, creation ASC",
		(subdomain, exclude, UNFINISHED, cart.UPDATE_LICENCE),
		pluck=True,
	)


def unpaid_renewals(subdomain: str) -> tuple[list[str], list[str]]:
	"""The renewal orders of the server that are submitted and unpaid and that the owner did not close or hold, the newest first, as
	(open, stale): a renewal made before the last payment of the server (any paid order that counts for its plan) is stale."""
	paid = frappe.db.sql(
		"SELECT MAX(hosting_paid_at) FROM `tabSales Order` WHERE hosting_subdomain = %s AND docstatus < 2 AND hosting_state IN %s",
		(subdomain, plan.COUNTING),
	)[0][0]
	rows = frappe.db.sql(
		"SELECT name, creation FROM `tabSales Order` WHERE hosting_subdomain = %s AND docstatus = 1 AND hosting_action = %s"
		" AND hosting_kind = %s AND IFNULL(hosting_state, '') = '' AND status NOT IN ('Closed', 'On Hold', 'Completed')"
		" ORDER BY creation DESC",
		(subdomain, cart.UPDATE_LICENCE, plan.RENEW),
	)
	# `creation` is the clock of the site and `hosting_paid_at` is UTC
	cutoff = plan.local(paid) if paid else None
	live = [name for name, creation in rows if not cutoff or creation > cutoff]
	return live, [name for name, _creation in rows if name not in live]


def open_renewal(subdomain: str) -> str | None:
	"""The one open renewal order of the server (the payment reminders make it; the customer's own button returns it), or None. An
	unpaid renewal made before the last payment of the server is stale: it is not the open one."""
	live, _stale = unpaid_renewals(subdomain)
	return live[0] if live else None


def earlier_unfinished(order: str) -> str | None:
	"""The paid order of the same server that comes before this one and is not finished: the host runs of one server are served in
	the paid order, never two at once, and an earlier one that waits for the owner holds the later ones. None when the order
	may go (also for the order that makes the server)."""
	row = frappe.db.get_value(
		"Sales Order", order, [cart.SUBDOMAIN, cart.ACTION, cart.PAID_AT, "creation"], as_dict=True
	)
	if not row or row[cart.ACTION] != cart.UPDATE_LICENCE or not row[cart.SUBDOMAIN]:
		return None
	for name in unfinished_orders(row[cart.SUBDOMAIN], exclude=order):
		other = frappe.db.get_value("Sales Order", name, [cart.PAID_AT, "creation"], as_dict=True)
		if (other[cart.PAID_AT] or datetime.min, other.creation) < (
			row[cart.PAID_AT] or datetime.min,
			row.creation,
		):
			return name
	return None


def wake_next(order: str) -> None:
	"""The order is finished: the next paid order of the server may be handed over now, not at the next look of the job."""
	from fossdoc_shop.hosting import handover

	subdomain = frappe.db.get_value("Sales Order", order, cart.SUBDOMAIN)
	for name in unfinished_orders(subdomain or "", exclude=order):
		if frappe.db.get_value("Sales Order", name, cart.STATE) == "paid":
			handover.enqueue_handover(name)
			break
