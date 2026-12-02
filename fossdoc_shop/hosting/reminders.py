"""The payment reminders of the rented servers: the renewal order, the letters and the fee of a late payment.

Once a day (`enqueue_run`, the cron of the hooks) the job walks the servers. A week before the day "Оплачено до" of a server
it makes ONE open renewal order (`servers.open_renewal`) and mails the account of the server a letter with the link to it; the
letter is repeated every 3 days. Each letter after the first one of an order and dated after "Оплачено до" adds 200 UAH to the
order (one row of the fee item, its quantity is the number of fees, at most 10). The last letter, 5 days before the server is
deleted (two months after "Оплачено до"), is the final warning; it is copied to the owner. Nothing is deleted or switched off
here: the owner does it by hand, as before.

One switch, `Hosting Settings.payment_reminders_enabled`, gates the daily run. A test names ONE server and ONE address
(`run(as_of=..., only=..., mail_to=...)`): only that server is touched and only that address gets mail.

The order of the locks is the one of the Pay button: the lock of the server, then the lock of the payment of the order
(`payment_state.document_lock`, the one that the Pay button takes), then a fresh snapshot, then every read, the fee and the
letter, and the commit is the LAST statement inside the locks, so a press of Pay either waits and sees the fee or has made
its payment request before the job looked.
"""

import json
import traceback
from contextlib import nullcontext
from datetime import date, datetime, timedelta

import frappe
from frappe.utils import add_days

from fossdoc_shop import payment_state
from fossdoc_shop.hosting import cart, handover, plan, reservation, servers, state, store, validate
from fossdoc_shop.templates.pages.order import unpaid_amount

REMINDER_NOTIFICATION = "Нагадування про оплату сервера FossDoc"
FINAL_NOTIFICATION = "Остаточне попередження: сервер FossDoc буде видалено"
REGULAR, FINAL = "regular", "final"

LATE_FEE = 200  # UAH, one fee
MAX_FEES = 10  # the most fees of one order
FIRST_BEFORE = 7  # days before "Оплачено до": the first letter
CADENCE = 3  # days between two letters
DELETION_MONTHS = 2  # the server is deleted this many months after "Оплачено до"
FINAL_BEFORE_DELETION = 5  # days before the deletion: the final letter
BATCH = 100
JOB_TIMEOUT = 3600
LOCK_SECONDS = 5
# a name that a server holds: ordered, and a tombstone once its package was handed over (a live server is a tombstone)
SERVER_STATUSES = (reservation.ORDERED, reservation.TOMBSTONE)
HOLD_STATUSES = ("Closed", "On Hold", "Completed")
PAID_REQUESTS = ("Paid", "Partially Paid", "Payment Ordered")


def enqueue_run():
	"""The cron entry: the run goes to the long queue (the default 300 seconds of a cron job could kill the loop)."""
	frappe.enqueue(
		"fossdoc_shop.hosting.reminders.run",
		queue="long",
		timeout=JOB_TIMEOUT,
		job_id=f"payment_reminders::{frappe.local.site}",
		deduplicate=True,
	)


def clock(as_of=None) -> datetime:
	"""The moment of the run, UTC: now, or the day `as_of` at the time of day it is now (a test shifts the days, not the clock)."""
	now = state.utcnow().replace(microsecond=0)
	if not as_of:
		return now
	day = date.fromisoformat(as_of) if isinstance(as_of, str) else as_of
	if isinstance(day, datetime):
		day = day.date()
	return plan.utc(datetime.combine(day, plan.local(now).time()))


def dates_of(row) -> tuple[date, date, date]:
	"""(first letter, final letter, deletion) of the server: the days of the site, from "Оплачено до" and its anchor day."""
	anchor = row.anchor_day or plan.anchor_of(row.paid_until)
	delete = plan.local(plan.add_local_months(row.paid_until, DELETION_MONTHS, anchor)).date()
	return (
		fee_boundary(row) - timedelta(days=FIRST_BEFORE),
		delete - timedelta(days=FINAL_BEFORE_DELETION),
		delete,
	)


def fee_boundary(row) -> date:
	"""The day after which a letter carries a fee: the day "Оплачено до" that the customer sees. The one place to move it."""
	return plan.local(row.paid_until).date()


def next_letter(
	today: date, first: date, final: date, delete: date, count: int, last_day: date | None
) -> str | None:
	"""Which letter the order gets today: None, REGULAR or FINAL. `count` letters were sent, the last on `last_day` (a day of the
	site). A regular letter comes every `CADENCE` days from the LAST SENT one (a missed day shifts the rest, never bursts) while
	today is not later than the final day less one cadence; the final letter comes on or after its day, once."""
	if today > delete:
		return None
	if count and (last_day or date.min) >= final:
		return None  # the final letter was sent (only a final letter can go on or after its day)
	if today >= final:
		return FINAL  # also as the very first letter of an order, and then without a fee
	if count == 0:
		return REGULAR if today >= first else None
	return (
		REGULAR
		if (last_day or date.min) + timedelta(days=CADENCE) <= today <= final - timedelta(days=CADENCE)
		else None
	)


def counter(order: str | None) -> tuple[int, date | None]:
	"""(letters sent, the day of the last one) of the order; (0, None) for no order."""
	if not order:
		return 0, None
	row = frappe.db.get_value("Sales Order", order, [cart.REMIND_COUNT, cart.REMIND_AT], as_dict=True)
	at = row[cart.REMIND_AT]
	return int(row[cart.REMIND_COUNT] or 0), plan.local(at).date() if at else None


def candidates(only: str | None = None):
	"""The servers to look at, in batches of `BATCH` by name (keyset, so every server is visited whatever their number). `only`
	names one server: a name that is not a server is an error and not an empty run."""
	if only:
		row = frappe.db.get_value(store.DOCTYPE, only, ["name", "account", "status"], as_dict=True)
		if not row or row.status not in SERVER_STATUSES:
			raise ValueError(f"{only} is not an ordered server")
		yield [row]
		return
	last = ""
	while True:
		rows = frappe.db.sql(
			"SELECT name, account FROM `tabHosted Domain` WHERE status IN %s AND IFNULL(seats, 0) > 0"
			" AND paid_until IS NOT NULL AND IFNULL(first_order, '') != '' AND name > %s ORDER BY name LIMIT %s",
			(SERVER_STATUSES, last, BATCH),
			as_dict=True,
		)
		if not rows:
			return
		yield rows
		last = rows[-1].name


def run(as_of=None, only=None, mail_to=None, dry=False) -> dict:
	"""The daily job (`as_of`, `only`, `mail_to` are for a test: see the head of the module). `dry` writes and sends nothing and
	lists what would be done, also while the switch is off. Returns the report."""
	test = bool(as_of or only or mail_to)
	if test and not dry and not (only and mail_to):
		raise ValueError("a test run names one server (only) and one address (mail_to)")
	config = store.settings()
	if not config["enabled"]:
		return {"skipped": "off"}
	if not (test or dry or config["reminders"]):
		return {
			"skipped": "off"
		}  # the switch gates the daily run; a dry run and a named test run are not gated
	report = {
		"visited": 0,
		"orders": 0,
		"letters": 0,
		"fees": 0,
		"fee_errors": 0,
		"errors": 0,
		"skipped": 0,
		"plan": [],
	}
	at = clock(as_of)
	today = plan.local(at).date()
	for batch in candidates(only):
		for server in batch:
			report["visited"] += 1
			try:
				step(server, at, today, mail_to, dry, report)  # commits itself, inside its innermost lock
			except Exception:  # noqa: BLE001 - one broken server does not stop the rest
				frappe.db.rollback()
				report["errors"] += 1
				frappe.log_error(
					title="Payment reminder failed", message=f"{server.name}\n{traceback.format_exc()}"
				)
				frappe.db.commit()
	return report


def step(server, at: datetime, today: date, mail_to: str | None, dry: bool, report: dict) -> None:
	"""One server: the order, the fee and the letter of today, if it is the day. Everything is read inside the locks."""
	with handover.order_lock("remind:" + server.name, LOCK_SECONDS) as got:
		if not got:
			report["skipped"] += 1
			return
		name = servers.open_renewal(server.name)  # only to know which order to lock
		with payment_state.document_lock("Sales Order", name) if name else nullcontext(True) as paying:
			if not paying:
				report["skipped"] += 1  # a press of Pay is at work: the next run
				return
			frappe.db.commit()  # a fresh snapshot AFTER both locks, as overrides.make_payment_request
			row = servers.owned(server.name, server.account)
			if not row or servers.base_state(row) not in servers.ACCEPTS:
				return
			if row.topup_order or servers.unfinished_orders(row.name):
				return  # a paid order is on its way
			order = servers.open_renewal(row.name)
			if order != name:
				return  # changed since the first look: the next run
			row.anchor_day = frappe.db.get_value(store.DOCTYPE, row.name, "anchor_day")
			first, final, delete = dates_of(row)
			count, last_day = counter(order)
			kind = next_letter(today, first, final, delete, count, last_day)
			if kind is None or dry:
				if kind:
					report["plan"].append((row.name, kind, bool(order), count + 1))
				return
			close_stale_renewals(row.name)
			if not order:
				order = create_renewal(row, at)
				if not order:
					frappe.db.commit()  # the stale closes and the log are written: commit before the locks go
					return
				report["orders"] += 1
			n = count + 1
			frappe.db.sql(
				"UPDATE `tabSales Order` SET hosting_remind_count = %s, hosting_remind_at = %s"
				" WHERE name = %s AND IFNULL(hosting_remind_count, 0) = %s",
				(n, at, order, count),
			)
			if state.changed() != 1:
				frappe.db.rollback()
				return
			if n >= 2 and today > fee_boundary(row):
				add_fee(order, report)
			queue_letter(order, kind, mail_to, row, today)
			report["letters"] += 1
			frappe.db.commit()  # the LAST statement, still inside the locks


def close_stale_renewals(subdomain: str) -> None:
	"""The unpaid renewals that a later payment of the server made stale (the plan of their payment would not fit) are closed, so
	that an old link in an old letter does not take money; a renewal with a payment in progress is left alone."""
	from erpnext.selling.doctype.sales_order.sales_order import update_status

	for name in servers.unpaid_renewals(subdomain)[1]:
		with payment_state.document_lock("Sales Order", name, LOCK_SECONDS) as got:
			if not got:
				continue  # a press of Pay is at work on it: the next run
			frappe.db.commit()  # a fresh snapshot after the lock, as the Pay button does
			if not payment_state.state_of("Sales Order", name):
				update_status("Closed", name)
				frappe.db.commit()  # before the lock is released


def create_renewal(row, at: datetime) -> str | None:
	"""The open renewal order of the server, made as the cart makes it (the header of the last paid order, the rental line with
	all the seats at the price of the shop), submitted. None (and a log) when the price of the shop does not fit the order."""
	source = frappe.db.sql(
		"SELECT name FROM `tabSales Order` WHERE hosting_subdomain = %s AND docstatus < 2 AND hosting_state IN %s"
		" ORDER BY hosting_paid_at DESC, creation DESC LIMIT 1",
		(row.name, plan.COUNTING),
		pluck=True,
	)
	source = frappe.get_doc("Sales Order", source[0] if source else row.first_order)
	rate, currency = servers.price()
	if not rate or currency != source.currency:
		frappe.log_error(
			title="Payment reminder: no price for the renewal",
			message=f"{row.name}: the price of the shop does not fit the order",
			reference_doctype="Sales Order",
			reference_name=source.name,
		)
		return None
	day = plan.local(at).date()
	order = frappe.get_doc(
		{
			"doctype": "Sales Order",
			"customer": frappe.db.get_value(store.DOCTYPE, row.name, "customer") or source.customer,
			"company": source.company,
			"order_type": cart.CART_ORDER_TYPE,
			"contact_email": row.account,
			"language": source.language or "uk",
			"currency": source.currency,
			"selling_price_list": source.selling_price_list,
			"conversion_rate": source.conversion_rate,
			"price_list_currency": source.price_list_currency,
			"plc_conversion_rate": source.plc_conversion_rate,
			"customer_address": source.customer_address,
			"shipping_address_name": source.shipping_address_name,
			"contact_person": source.contact_person,
			"taxes_and_charges": source.taxes_and_charges,
			"taxes": [tax.as_dict(no_default_fields=True) for tax in source.get("taxes") or []],
			"payment_schedule": [],
			"transaction_date": day,
			"delivery_date": add_days(day, 7),
			cart.SUBDOMAIN: row.name,
			cart.ORG_NAME: row.org_name,
			cart.ADMIN_EMAIL: frappe.db.get_value("User", row.account, "email") or row.account,
			cart.ACTION: cart.UPDATE_LICENCE,
			cart.KIND: plan.RENEW,
			"items": [
				{
					"item_code": cart.RENTAL_ITEM,
					"qty": int(row.seats),
					"rate": rate,
					"delivery_date": add_days(day, 7),
				}
			],
		}
	)
	order.flags.ignore_permissions = True
	order.insert()  # check_topup_order runs: the server is the account's and the line pays for all its seats
	order.submit()
	return order.name


def fee_allowed(doc) -> bool:
	"""Whether the order may get a fee: an open, unpaid order in hryvnia, with no payment booked on it."""
	return (
		doc.docstatus == 1
		and not doc.get(cart.STATE)
		and not doc.advance_paid
		and doc.status not in HOLD_STATUSES
		and doc.currency == "UAH"
		and not frappe.db.exists(
			"Payment Request",
			{
				"reference_doctype": "Sales Order",
				"reference_name": doc.name,
				"docstatus": 1,
				"status": ["in", list(PAID_REQUESTS)],
			},
		)
	)


def add_fee(order: str, report: dict) -> None:
	"""One more fee on the order (the quantity of the fee row, at most `MAX_FEES`), with ERPNext's own "Update Items" so that the
	totals, the taxes and the schedule are recomputed. A payment in progress gets no fee this time (it is not made up later). A
	failure is rolled back to the savepoint, logged and counted, and never stops the letter."""
	doc = frappe.get_doc("Sales Order", order)
	fee = next((row for row in doc.items if row.item_code == cart.LATE_FEE_ITEM), None)
	if not fee_allowed(doc) or (fee and fee.qty >= MAX_FEES):
		return
	frappe.db.savepoint("fee")
	try:
		pay = payment_state.state_of("Sales Order", order)
		if pay and (pay["state"] == payment_state.PROCESSING or pay["irequest"] or pay["recent"]):
			return
		if pay:  # an abandoned request: ERPNext does not cancel it and would ask the next payment for the fee alone
			frappe.get_doc("Payment Request", pay["request"]).cancel()
		before = unpaid_amount(doc)
		rows = [
			{
				"docname": row.name,
				"item_code": row.item_code,
				"qty": row.qty + 1 if row is fee else row.qty,
				"rate": row.rate,
				"uom": row.uom,
				"conversion_factor": row.conversion_factor,
				"delivery_date": str(row.delivery_date),
			}
			for row in doc.items
		]
		if not fee:
			rows.append(
				{
					"item_code": cart.LATE_FEE_ITEM,
					"qty": 1,
					"rate": LATE_FEE,
					"conversion_factor": 1,
					"delivery_date": str(doc.items[0].delivery_date),
				}
			)
		from erpnext.controllers.accounts_controller import update_child_qty_rate

		update_child_qty_rate("Sales Order", json.dumps(rows), order)
		delta = unpaid_amount(frappe.get_doc("Sales Order", order)) - before
		if abs(delta - LATE_FEE) > 0.005:
			raise ValueError(f"the fee changed the sum to pay by {delta}")
		report["fees"] += 1
	except Exception:  # noqa: BLE001 - the letter goes on without the fee
		frappe.db.rollback(save_point="fee")
		report["fee_errors"] += 1
		frappe.log_error(
			title="Payment reminder: the fee was not added",
			message=traceback.format_exc(),
			reference_doctype="Sales Order",
			reference_name=order,
		)


def info_of(doc, row, today: date) -> dict:
	"""The facts of a letter, read from the saved order: nothing in the text claims a fee that is not there."""
	from fossdoc_shop.branding import brand

	_first, _final, delete = dates_of(row)
	fees = [item for item in doc.items if item.item_code == cart.LATE_FEE_ITEM]
	return {
		"address": f"https://{validate.derived_domain(row.name)}",
		"paid_until": fee_boundary(row),
		"overdue": today > fee_boundary(row),
		"deletion": delete,
		"amount": unpaid_amount(doc),
		"currency": doc.currency,
		"fee_total": sum(item.amount for item in fees),
		"order_url": f"{brand()['orders_url']}/{doc.name}",
		"number": doc.get(cart.REMIND_COUNT),
	}


def queue_letter(order: str, kind: str, mail_to: str | None, row, today: date) -> None:
	"""Put the letter into the mail queue (the same transaction; the sending is not ours). It goes to the e-mail that the order
	froze, in the language of the order; the final letter is copied to the owner. A test run goes to `mail_to` alone, with no
	copy, and says so in the subject."""
	doc = frappe.get_doc("Sales Order", order)
	notification = frappe.get_doc(
		"Notification", FINAL_NOTIFICATION if kind == FINAL else REMINDER_NOTIFICATION
	)
	previous = frappe.local.lang
	frappe.local.lang = doc.language or previous
	try:
		context = {"doc": doc, "info": info_of(doc, row, today)}
		subject = frappe.render_template(notification.subject, context)
		if kind == FINAL:
			subject += f" [{validate.derived_domain(row.name)}]"
		if mail_to:
			subject = f"[TEST {order}] {subject}"
		frappe.sendmail(
			recipients=[mail_to or doc.contact_email],
			cc=[store.settings()["failure_mail"] or store.default_of("failure_mail")]
			if kind == FINAL and not mail_to
			else None,
			subject=subject,
			message=frappe.render_template(notification.message, context),
			reference_doctype="Sales Order",
			reference_name=order,
			now=False,
		)
	finally:
		frappe.local.lang = previous
