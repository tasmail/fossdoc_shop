"""The "your server is ready" e-mail (plan 4.5): once, after `done`, to the frozen administrator e-mail.

The state of the mail is `hosting_ready_state` of the order: `none -> sending -> sent | failed`. A guarded update moves
`none -> sending`, so of two jobs only one sends; `sending` has a lease, and a job moves a `sending` that is older
than the lease (a crash between the update and the mail) to `failed`; only a `failed` mail is sent again, by the
owner. The recipient is the e-mail that the server froze when the name was reserved, never the one of a payment. The
text is the Notification of the app (the managers edit it in the desk), in the language of the order.
"""

import frappe

from fossdoc_shop.hosting import cart, state, store, validate

NOTIFICATION = "Сервер FossDoc готовий"
JOB_TIMEOUT = 300


def enqueue_ready(order: str, again: bool = False) -> None:
	"""After the commit of the request that moved the order to `done`."""
	frappe.enqueue(
		"fossdoc_shop.hosting.ready_mail.deliver",
		queue="short",
		timeout=JOB_TIMEOUT,
		order=order,
		again=again,
		job_id=f"hosting_ready::{frappe.local.site}::{order}",
		deduplicate=True,
		enqueue_after_commit=True,
	)


def ready_info(doc) -> dict:
	"""For the template of the letter: the address of the server and the e-mail that the one-time code goes to."""
	subdomain = doc.get(cart.SUBDOMAIN)
	return {
		"address": f"https://{validate.derived_domain(subdomain)}" if subdomain else "",
		"email": doc.get(cart.ADMIN_EMAIL) or "",
	}


def deliver(order: str, again: bool = False) -> str:
	"""Send the mail once. Returns sent | skipped | failed. `again` is the owner's "send again" (only from `failed`)."""
	row = frappe.db.get_value(
		"Sales Order",
		order,
		[cart.STATE, cart.SUBDOMAIN, cart.ADMIN_EMAIL, cart.INSTANCE, "language"],
		as_dict=True,
	)
	if not row or row[cart.STATE] != "done":
		return "skipped"  # never before `done`
	first = frappe.db.get_value(store.DOCTYPE, row[cart.SUBDOMAIN], "first_order")
	if first != order:
		return "skipped"  # an order of a name that was already deployed: an extension sends nothing
	if not state.ready_move(
		order, ("failed",) if again else ("", "none"), "sending", state.lease_end(state.READY_LEASE_MINUTES)
	):
		return "skipped"
	frappe.db.commit()  # `sending` is visible to the other job before the mail goes out
	try:
		send(order, row)
	except Exception as error:  # noqa: BLE001
		frappe.db.rollback()
		frappe.log_error(
			title="The mail that the server is ready was not sent",
			message=f"{order}: {type(error).__name__}",
			reference_doctype="Sales Order",
			reference_name=order,
		)
		state.ready_move(order, ("sending",), "failed")
		frappe.db.commit()
		return "failed"
	state.ready_move(order, ("sending",), "sent")
	frappe.db.commit()
	return "sent"


def send(order: str, row) -> None:
	"""The letter itself. The recipient is the frozen address of the order, checked once more against the rules of
	the server."""
	address = row[cart.ADMIN_EMAIL] or ""
	if not validate.admin_email_valid(address):
		raise ValueError("admin_email")
	doc = frappe.get_doc("Sales Order", order)
	previous = frappe.local.lang
	frappe.local.lang = row.language or previous
	try:
		notification = frappe.get_doc("Notification", NOTIFICATION)
		context = {"doc": doc}
		frappe.sendmail(
			recipients=[address],
			subject=frappe.render_template(notification.subject, context),
			message=frappe.render_template(notification.message, context),
			reference_doctype="Sales Order",
			reference_name=order,
			now=True,
		)
	finally:
		frappe.local.lang = previous


def send_again(order: str) -> bool:
	"""The owner's button: only for a mail that failed."""
	if frappe.db.get_value("Sales Order", order, cart.READY_STATE) != "failed":
		return False
	enqueue_ready(order, again=True)
	return True


def retry(at) -> dict:
	"""The part of the 5-minute job: a mail stuck in `sending` is `failed` (the owner may send it again), and a server
	that is `done` whose mail was never started is started (the enqueue after the commit was lost)."""
	stuck = frappe.db.sql(
		"SELECT name FROM `tabSales Order` WHERE hosting_ready_state = 'sending' AND hosting_ready_until < %s",
		(at,),
		pluck=True,
	)
	failed = [order for order in stuck if state.ready_move(order, ("sending",), "failed")]
	waiting = frappe.db.sql(
		"SELECT so.name FROM `tabSales Order` so JOIN `tabHosted Domain` hd ON hd.name = so.hosting_subdomain"
		" AND hd.first_order = so.name WHERE so.hosting_state = 'done' AND IFNULL(so.hosting_ready_state, '') IN ('', 'none')",
		pluck=True,
	)
	for order in waiting:
		enqueue_ready(order)
	return {"ready_failed": len(failed), "ready_started": len(waiting)}
