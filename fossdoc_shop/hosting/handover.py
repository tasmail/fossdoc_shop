"""The hand-over of a paid server (plan 4.2 and 4.4): the hook after a payment, the guarded claim, the transport, the
owner's marks, the choice of another name and the retry job.

The rules, in the order the code applies them:

- `on_paid` runs inside the payment callback. It moves the order `'' -> paid` once, takes the name (`reserved ->
  ordered`) or finds it lost (`name_lost`), and enqueues `handover` after the commit. It never runs a transport and a
  failure of it never undoes the payment. It calls no function that commits (`reservation.reserve` does).
- `handover` and the retry job start with the same compare-and-set (`state.claim`): only the caller that changed the
  row goes on, so the hook and the job never both prepare and launch.
- `done` is terminal: `apply_result` moves an order to `done` from any state that is not `done` and moves it to nothing
  from `done`; every other result holds only for the attempt it names, so a late `failed` cannot overwrite `done` and
  a result of an old attempt changes nothing.
- the name becomes a tombstone when its package is first made ready for the owner (the Manual transport's `prepare`);
  `blocked` is set only by the owner's mark `refused`.
"""

from datetime import timedelta

import frappe
from frappe import _

from fossdoc_shop.hosting import (
	cart,
	namecheck,
	package,
	plan,
	reservation,
	servers,
	state,
	store,
	topup_mail,
	transport,
	validate,
)

JOB_TIMEOUT = 300
# the results that a transport or the owner reports
STARTED, DONE, FAILED, UNKNOWN, REFUSED = "started", "done", "failed", "unknown", "refused"
RESULTS = (STARTED, DONE, FAILED, UNKNOWN, REFUSED)
# where each result may come from (the state of the order); `done` is never a source
LIVE = ("handing_over", "handed_over", "started", "unknown")
FROM_STATES = {
	STARTED: ("handing_over", "handed_over", "unknown"),
	DONE: ("paid", "handing_over", "handed_over", "started", "unknown", "failed"),
	FAILED: LIVE,
	UNKNOWN: LIVE,
	REFUSED: (*LIVE, "failed"),
}
MAX_REASON = 140


def log(title: str, order: str, error: BaseException | None = None) -> None:
	"""An Error Log entry that names the order and the kind of error and nothing else: an exception text could carry
	a value of the package, so it is not copied."""
	frappe.log_error(
		title=title,
		message=f"{order}: {type(error).__name__}" if error else order,
		reference_doctype="Sales Order",
		reference_name=order,
	)


# --- the hook after the payment -----------------------------------------------------------------------------------


def on_paid(request, paid_at=None) -> None:
	"""After the payment of a Sales Order of a rented server (`hosted`: a server address AND the rental line)."""
	if request.get("reference_doctype") != "Sales Order" or not request.get("reference_name"):
		return
	order = request.reference_name
	try:
		if not cart.is_hosted_order(order):
			return
		_on_paid(order, request.get("name"), paid_at or state.utcnow())
	except Exception as error:  # noqa: BLE001 - whatever goes wrong here, the payment stays booked
		log("The hand-over of the paid server was not started", order, error)


def _on_paid(order: str, payment: str | None, paid_at) -> None:
	# the plan of a payment of a server may have moved the moment of the payment after a later one (hosting/plan.py): keep it
	kept = frappe.db.get_value("Sales Order", order, cart.PAID_AT)
	if kept and paid_at and kept > paid_at:
		paid_at = kept
	# the guard of the double payment: the first call moves '' -> paid, a second one changes nothing
	if not state.move(order, "paid", ("",), values={cart.PAID_AT: paid_at, cart.ATTEMPT: 0}):
		state.comment(order, f"Second payment booked ({payment or 'a Payment Request'}).")
		return
	if frappe.db.get_value("Sales Order", order, cart.ACTION) == cart.UPDATE_LICENCE:
		_on_paid_update(order)
		return
	try:
		ours = take_name(order)
	except Exception as error:  # noqa: BLE001 - the state of the name is not known: flagged for the owner, not retried
		log("The name of the paid server could not be taken", order, error)
		state.move(order, "failed", ("paid",), values={cart.NOTE: "name_error"})
		return
	if ours:
		enqueue_handover(order)
		return
	state.move(order, "name_lost", ("paid",))
	state.comment(order, "The name is no longer ours: the customer is asked for another one.")


def _on_paid_update(order: str) -> None:
	"""A paid new licence of a server of the account: it takes no name. The server must still be one that the host
	accepts and only one new licence is on its way at a time; a payment that finds otherwise is for the owner (the money
	is taken)."""
	from fossdoc_shop.hosting import servers

	subdomain = frappe.db.get_value("Sales Order", order, cart.SUBDOMAIN)
	account = frappe.db.get_value("Sales Order", order, "contact_email")
	row = servers.owned(subdomain, account)
	if not row or servers.base_state(row) not in servers.ACCEPTS:
		state.move(order, "failed", ("paid",), values={cart.NOTE: "server_state"})
		return
	servers.claim_topup(
		order, subdomain
	)  # the place for the next order; a second paid order waits for the first
	enqueue_handover(order)


def take_name(order: str) -> bool:
	"""`reserved -> ordered` for this order, in one locked read and update (no commit: the hook runs inside the
	payment). True when the name is the order's: the row is still reserved for the order's account (the lazy rule: an
	expired row stays valid for its own account until another account takes it over) or is already ordered by this order.
	An order of another type, or a name another order holds, is `name_lost`."""
	values = frappe.db.get_value(
		"Sales Order", order, [cart.SUBDOMAIN, "contact_email", "customer"], as_dict=True
	)
	if not values or not values[cart.SUBDOMAIN]:
		return False
	rows = frappe.db.sql(
		"SELECT status, account, first_order FROM `tabHosted Domain` WHERE name = %s FOR UPDATE",
		(values[cart.SUBDOMAIN],),
		as_dict=True,
	)
	if not rows:
		return False
	row = rows[0]
	if row.status in (reservation.ORDERED, reservation.TOMBSTONE):
		return row.first_order == order
	if row.status != reservation.RESERVED or row.first_order not in (None, "", order):
		return False
	if values.contact_email and row.account != values.contact_email:
		return False
	frappe.db.set_value(
		store.DOCTYPE,
		values[cart.SUBDOMAIN],
		{"status": reservation.ORDERED, "first_order": order, "customer": values.customer},
		update_modified=True,
	)
	return True


def enqueue_handover(order: str) -> None:
	"""After the commit of the request, in a job: the transport never runs inside a payment callback."""
	frappe.enqueue(
		"fossdoc_shop.hosting.handover.handover",
		queue="short",
		timeout=JOB_TIMEOUT,
		order=order,
		job_id=f"hosting_handover::{frappe.local.site}::{order}",
		deduplicate=True,
		enqueue_after_commit=True,
	)


# --- the hand-over ------------------------------------------------------------------------------------------------


def handover(order: str) -> str:
	"""Claim the order, build the package and hand it over with the transport of the setting. Returns what happened
	(for the tests): skipped | released | failed | refused | unknown | handed_over | started."""
	if wait_for_earlier(order):
		return "waiting"
	attempt = state.claim(order)
	if attempt is None:
		return "skipped"
	config = store.settings()
	try:
		return _handover(order, attempt, config)
	except Exception as error:  # noqa: BLE001
		frappe.db.rollback()
		log("The hand-over of the server failed", order, error)
		result = release(order, attempt, "error", config)
		frappe.db.commit()
		return result


def licence_ended_before_launch(order: str) -> bool:
	"""Added seats that waited behind an earlier payment are checked again when they finally go: the end of the licence that they
	carry must still be ahead (the plan checked it at the payment only). Then the owner is told instead of a doomed update."""
	row = frappe.db.get_value(
		"Sales Order", order, [cart.KIND, cart.PAID_UNTIL, cart.ANCHOR_DAY], as_dict=True
	)
	if not row or row[cart.KIND] != plan.SEATS or not row[cart.PAID_UNTIL]:
		return False
	buffer = store.settings()["licence_buffer_months"]
	expires = plan.add_local_months(
		row[cart.PAID_UNTIL], buffer, row[cart.ANCHOR_DAY] or plan.anchor_of(row[cart.PAID_UNTIL])
	)
	return expires <= state.utcnow() + timedelta(days=plan.MIN_LICENCE_DAYS)


def wait_for_earlier(order: str) -> bool:
	"""The host runs of one server go in the paid order and never two at once: an order whose earlier payment of the server is not
	finished waits (no attempt is spent). When the earlier one waits for the owner (failed or unknown) the later one says so in its
	note, so that the owner sees what holds it."""
	earlier = servers.earlier_unfinished(order)
	if not earlier:
		return False
	holding = frappe.db.get_value("Sales Order", earlier, cart.STATE) in ("failed", "unknown")
	if holding and frappe.db.get_value("Sales Order", order, cart.NOTE) != "waits_for_earlier":
		frappe.db.set_value("Sales Order", order, cart.NOTE, "waits_for_earlier", update_modified=False)
		frappe.db.commit()
	return True


def _handover(order: str, attempt: int, config: dict) -> str:
	try:
		made = package.build(order, config["host"])
	except package.PackageError as error:
		frappe.db.rollback()
		if error.code == "licence":
			# the order cannot get a licence (it is not a rental the generator takes): retrying changes nothing, so the
			# owner sees it at once, not after the attempts
			result = finish(order, attempt, UNKNOWN, "licence")
			from fossdoc_shop.hosting import automatic

			automatic.notify_review(order, "licence")
			return result
		result = release(order, attempt, error.code, config)
		frappe.db.commit()
		return result
	frappe.db.commit()  # the licence that the build may have made
	if licence_ended_before_launch(order):
		result = finish(order, attempt, UNKNOWN, "licence_ended")
		from fossdoc_shop.hosting import automatic

		automatic.notify_review(order, "licence_ended")
		return result
	chosen, fallback = transport.get_transport(config["transport"])
	note = "transport_fallback" if fallback else ""
	prepared = chosen.prepare(made)
	if prepared.kind == transport.FAILED:
		result = release(order, attempt, prepared.code or "prepare", config)
		frappe.db.commit()
		return result
	if prepared.kind == transport.REFUSED:
		return finish(order, attempt, REFUSED, prepared.code)
	if prepared.kind == transport.UNKNOWN:
		result = finish(order, attempt, UNKNOWN, prepared.code)
		review(chosen, order, prepared.code)  # not sent: the owner is told
		return result
	tombstone(order, made.subdomain)
	if not state.move(
		order, "handed_over", ("handing_over",), attempt=attempt, values={cart.NOTE: note or None}
	):
		frappe.db.rollback()
		return "skipped"
	frappe.db.commit()
	if not chosen.launches:
		return "handed_over"
	try:
		launched = chosen.launch(made)
	except Exception as error:  # noqa: BLE001 - what a launch did before it failed is not known: never sent again
		log("The launch of the server is not known", order, error)
		launched = transport.Result(transport.UNKNOWN, "launch_error")
	if launched.kind == transport.OK:
		return finish(order, attempt, STARTED, launched.code)
	if launched.kind == transport.FAILED:
		result = release(order, attempt, launched.code or "launch", config, ("handed_over",))
		frappe.db.commit()
		if result == "failed":
			review(chosen, order, launched.code or "launch")  # the attempts are used up
		return result
	if launched.kind == transport.REFUSED:
		return finish(order, attempt, REFUSED, launched.code)
	if launched.not_sent:  # certainly nothing went out: the order is marked and the owner told at once
		result = finish(order, attempt, UNKNOWN, launched.code)
		review(chosen, order, launched.code)
		return result
	# the outcome is not known: no automatic resend; the order stays `handed_over` and the owner is told
	state.move(order, "handed_over", ("handed_over",), attempt=attempt, values={cart.NOTE: "launch_unknown"})
	frappe.db.commit()
	return "unknown"


def review(chosen, order: str, code: str) -> None:
	"""The note to the owner for an order that the AUTOMATIC transport could not send (the manual way has the Desk page)."""
	if chosen.name == "automatic":
		from fossdoc_shop.hosting import automatic

		automatic.notify_review(order, code)


def finish(order: str, attempt: int, result: str, code: str = "") -> str:
	apply_result(order, result, attempt, reason=code or None)
	frappe.db.commit()
	return result


def release(
	order: str, attempt: int, code: str, config: dict, from_states: tuple[str, ...] = ("handing_over",)
) -> str:
	"""A clear failure: the lease is released with attempt + 1 and the order is tried again by the job; after the
	number of attempts of the settings it waits for the owner as `failed`."""
	next_attempt = attempt + 1
	if next_attempt >= config["max_attempts"]:
		moved = state.move(
			order,
			"failed",
			from_states,
			attempt=attempt,
			values={cart.ATTEMPT: next_attempt, cart.NOTE: code},
		)
		return "failed" if moved else "skipped"
	moved = state.move(
		order,
		"paid",
		from_states,
		attempt=attempt,
		values={cart.ATTEMPT: next_attempt, cart.NOTE: code},
	)
	return "released" if moved else "skipped"


def tombstone(order: str, subdomain: str) -> None:
	"""The package of the name is ready for the owner: the name is never offered again (a re-deploy of a removed
	name reuses its old data). Only the row that this order ordered."""
	frappe.db.sql(
		"UPDATE `tabHosted Domain` SET status = %s WHERE name = %s AND status = %s AND first_order = %s",
		(reservation.TOMBSTONE, subdomain, reservation.ORDERED, order),
	)


# --- the results --------------------------------------------------------------------------------------------------


def apply_result(
	order: str,
	result: str,
	attempt: int | None = None,
	*,
	by_owner: bool = False,
	reason: str | None = None,
	fields: dict | None = None,
) -> bool:
	"""Apply a result of a transport or the owner's mark. True when the order changed.

	`done` applies from any live state and never from itself; the other results apply only to the attempt that is
	current (`attempt`), so a late `failed` (or the report of an attempt that the lease took away) changes nothing,
	and nothing moves a `done` order. `refused` blocks the name only when the owner marks it. Not committed here."""
	if result not in RESULTS:
		raise ValueError(result)
	if result == REFUSED and not by_owner and plan.has_later(order):
		# the host refused a payment that later payments of the server were planned on: it is HELD (like a failed one), the later
		# ones wait for the owner (their note says so) and none of them runs with seats and dates that count this one
		result, reason = FAILED, reason or "refused_mid_chain"
	reason = (reason or "").strip()[:MAX_REASON] or None
	values = {cart.NOTE: reason, **(fields or {})}  # `fields` (control fields) move together with the state
	if result == DONE:
		moved = state.move(order, DONE, FROM_STATES[DONE], values=values)  # any attempt: the server exists
	else:
		from_states = FROM_STATES[result]
		if (
			result == REFUSED
			and by_owner
			and frappe.db.get_value("Sales Order", order, cart.ACTION) == cart.UPDATE_LICENCE
		):
			from_states = (
				*from_states,
				"paid",
			)  # a later payment that waits (held by an earlier one) can be refused by the owner
		moved = state.move(order, result, from_states, attempt=attempt, values=values)
		if moved and result == REFUSED and by_owner and plan.tail_is_later(order):
			# a payment that planned a later order of the server committed after the check of `mark`: this one cannot be given up
			frappe.db.rollback()
			frappe.throw(_("Спочатку відхиліть пізніші замовлення цього сервера."), frappe.ValidationError)
		if moved and result == REFUSED and by_owner:
			frappe.db.sql(
				"UPDATE `tabHosted Domain` SET status = %s WHERE name = %s AND first_order = %s",
				(reservation.BLOCKED, frappe.db.get_value("Sales Order", order, cart.SUBDOMAIN), order),
			)
	if moved and result == DONE:
		subdomain = frappe.db.get_value("Sales Order", order, cart.SUBDOMAIN)
		tombstone(order, subdomain)
		servers.record_done(order)
		servers.wake_next(order)
		if frappe.db.get_value("Sales Order", order, cart.ACTION) == cart.UPDATE_LICENCE:
			topup_mail.enqueue(
				order
			)  # the host sends the buyer nothing for a new licence: the shop says it is done
	if moved and result == REFUSED:
		plan.forget(order)  # a refused order is no longer the tail of its chain
		servers.release_topup(
			order
		)  # the place of a refused payment goes to the next one at once, whoever refused
		servers.wake_next(order)
	if moved:
		state.comment(order, f"Hosting: {result}" + (f" ({reason})" if by_owner and reason else ""))
	return moved


def mark(order: str, result: str, reason: str | None = None, attempt: int | None = None) -> bool:
	"""The owner's mark on the hand-over page (System Manager only; checked by the page's methods). A payment of a server that a
	LATER payment of the same server was planned after cannot be refused: the later one was built on it, so the owner refuses from
	the end of the chain."""
	if result == REFUSED and plan.has_later(order):
		frappe.throw(_("Спочатку відхиліть пізніші замовлення цього сервера."), frappe.ValidationError)
	if result == DONE:
		return apply_result(order, DONE, by_owner=True, reason=reason)
	if attempt is None:
		attempt = int(frappe.db.get_value("Sales Order", order, cart.ATTEMPT) or 0)
	return apply_result(order, result, attempt, by_owner=True, reason=reason)


def requeue_problem(order: str) -> str | None:
	"""Why the order cannot be sent again (a word), None when it can. A new licence of a server that exists was paid for
	a server of the account: before it goes out it must pass what it passed at the payment (the server is the account's,
	is one that the host accepts and no other new licence is on its way), and one that was sent is never sent again."""
	row = frappe.db.get_value(
		"Sales Order",
		order,
		[cart.SUBDOMAIN, cart.ACTION, cart.DISPATCHES, "contact_email"],
		as_dict=True,
	)
	if not row:
		return "order"
	first = (
		frappe.db.get_value(store.DOCTYPE, row[cart.SUBDOMAIN], "first_order")
		if row[cart.SUBDOMAIN]
		else None
	)
	if row[cart.ACTION] != cart.UPDATE_LICENCE and not (first and first != order):
		return None
	if int(row[cart.DISPATCHES] or 0) > 0:
		return "update_sent"  # an update of a licence that was sent is never sent again: the top-up makes a new order
	server = servers.owned(row[cart.SUBDOMAIN], row["contact_email"])
	if not server or servers.base_state(server) not in servers.ACCEPTS:
		return "server_state"
	return "earlier" if servers.earlier_unfinished(order) else None


REQUEUE_TEXTS = {
	"update_sent": "This new licence was sent to the host before: it is never sent again. The customer orders it again.",
	"server_state": "The server is not the customer's, or it is removed or still being made: the licence cannot be sent.",
	"earlier": "An earlier payment of this server is not finished: it goes first (the host runs of a server go in the paid order).",
	"order": "No such order.",
}


def requeue(order: str) -> bool:
	"""The owner sends a `failed` or `unknown` order through the hand-over again. False when it cannot go (see
	`requeue_problem`); an earlier unfinished payment of the same server holds it back."""
	if frappe.db.get_value("Sales Order", order, cart.STATE) not in ("failed", "unknown"):
		return False
	if requeue_problem(order):
		return False
	row = frappe.db.get_value("Sales Order", order, [cart.RUN_ID], as_dict=True)
	# the attempts start again: the first clean error after the owner's request must not end in `failed` at once
	# the run of the last send is forgotten (it is kept at GitHub for the owner); the same order goes out again
	moved = state.move(
		order,
		"paid",
		("failed", "unknown"),
		values={
			cart.NOTE: None,
			cart.ATTEMPT: 0,
			cart.OLD_RUN_ID: (row[cart.RUN_ID] if row else None) or None,  # never taken for the new run
			cart.RUN_ID: None,
			cart.RUN_URL: None,
			cart.RUN_STATE: None,
			cart.RUN_AT: None,
			cart.POLL_AT: None,
			cart.DELETE_ATTEMPTS: 0,
		},
	)
	if moved:
		state.comment(order, "Hosting: hand-over requested again by the owner")
		enqueue_handover(order)
	return moved


def set_instance(order: str, value: str) -> bool:
	"""The owner marks a server that is done as suspended or removed ('' puts it back to active)."""
	if value not in ("", *cart.INSTANCES):
		raise ValueError(value)
	frappe.db.sql(
		"UPDATE `tabSales Order` SET hosting_instance = %s WHERE name = %s AND hosting_state = 'done'",
		(value or None, order),
	)
	moved = state.changed() == 1
	if moved:
		state.comment(order, f"Hosting: the server is marked {value or 'active'}")
	return moved


# --- the name after the payment -----------------------------------------------------------------------------------


def choose_name(order: str, subdomain: str) -> str:
	"""The customer picks another name after the payment (the first one was lost, or the host refused it). Called at
	the top level of a request (it commits, as `reservation.reserve` does). Returns `ok` or `taken`; raises on a name
	that breaks the rules or an order that is not waiting for a name."""
	if validate.subdomain_rule(subdomain) is not None:
		frappe.throw(
			_(
				"Цю адресу не можна використати: літери a-z, цифри та дефіс (не на початку й не в кінці), від 5 до 52 символів."
			),
			frappe.ValidationError,
		)
	verdict = namecheck.check(subdomain, store.settings()["reserved_names"])
	if verdict in (namecheck.RESERVED, namecheck.TAKEN):
		return "taken"
	with order_lock(order) as got:
		if not got:
			frappe.throw(_("Зачекайте і спробуйте ще раз."), frappe.ValidationError)
		frappe.db.commit()  # renews the snapshot: the reads below see what the other press committed
		row = frappe.db.get_value(
			"Sales Order",
			order,
			[cart.STATE, cart.ORG_NAME, cart.ADMIN_EMAIL, "contact_email", "customer"],
			as_dict=True,
		)
		if not row or row[cart.STATE] not in ("name_lost", "refused"):
			frappe.throw(_("Для цього замовлення нову адресу обирати не потрібно."), frappe.ValidationError)
		account = row.contact_email or ""
		# The one place where a Hosted Domain row is locked BEFORE a Sales Order row: `claim_for_order` locks the row of the NEW
		# name and then `state.move` (below) locks this order. It cannot invert with the rule "Sales Order, then Hosted Domain"
		# of the plans and of the runs: this order is in `name_lost` or `refused`, so no payment is planned for it and no run of
		# it ends (the paths that take the order first and the server of the order second), and the row of the new name is
		# not the server row of any other order that is paid or running.
		outcome = reservation.claim_for_order(
			store.FrappeStore(),
			account=account,
			subdomain=subdomain,
			order=order,
			customer=row.customer,
			org_name=row[cart.ORG_NAME] or "",
			admin_email=row[cart.ADMIN_EMAIL] or "",
			now=state.now(),
		)
		if outcome.kind != reservation.DONE:
			return "taken"
		store.set_dns_check(subdomain, verdict == namecheck.UNKNOWN)
		moved = state.move(
			order,
			"paid",
			("name_lost", "refused"),
			values={cart.SUBDOMAIN: subdomain, cart.ATTEMPT: 0, cart.NOTE: None},
		)
		if moved:
			state.comment(order, "The customer chose another name.")
		frappe.db.commit()
	if moved:
		enqueue_handover(order)
	return "ok"


from contextlib import contextmanager


@contextmanager
def order_lock(order: str, seconds: int = 10):
	"""A lock of the connection on the order (GET_LOCK), as `payment_state.document_lock`: two presses of the button
	are served one after the other."""
	import hashlib

	key = "fds_name:" + hashlib.sha1(f"{frappe.local.site}:{order}".encode()).hexdigest()
	got = frappe.db.sql("SELECT GET_LOCK(%s, %s)", (key, seconds))[0][0] == 1
	try:
		yield got
	finally:
		if got:
			frappe.db.sql("SELECT RELEASE_LOCK(%s)", (key,))


# --- the retry job ------------------------------------------------------------------------------------------------


def retry() -> dict:
	"""Every 5 minutes: the paid orders and the `handing_over` orders whose lease ran out go through `handover` again
	(the claim decides who runs)."""
	at = state.now()
	orders = frappe.db.sql(
		"SELECT name FROM `tabSales Order` WHERE IFNULL(hosting_state, '') = 'paid'"
		" OR (hosting_state = 'handing_over' AND hosting_lease_until < %s)",
		(at,),
		pluck=True,
	)
	for order in orders:
		enqueue_handover(order)
	return {"handover": len(orders)}
