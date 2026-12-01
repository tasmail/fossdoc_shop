"""The mail "the licence of your server is updated" (M5b): to the customer, once, after the run of the host succeeded.

The host sends the buyer nothing for a new licence, so this is the only word the customer gets. It says the address,
the seats and the end of the licence in plain words: no technical detail, no licence content. The recipient is the
e-mail of the account that the order froze, never one of a payment. The text is a Notification of the app (the managers
edit it in the desk), in the language of the order.
"""

import frappe

from fossdoc_shop.hosting import cart, plan, store, validate

NOTIFICATION = "Ліцензію сервера оновлено"
JOB_TIMEOUT = 300


def enqueue(order: str) -> None:
	"""After the commit of the request that moved the order to `done`; one job per order."""
	frappe.enqueue(
		"fossdoc_shop.hosting.topup_mail.deliver",
		queue="short",
		timeout=JOB_TIMEOUT,
		order=order,
		job_id=f"hosting_updated::{frappe.local.site}::{order}",
		deduplicate=True,
		enqueue_after_commit=True,
	)


def licence_updated_info(doc) -> dict:
	"""For the template of the letter: the address of the server, the seats and the end of the licence."""
	subdomain = doc.get(cart.SUBDOMAIN)
	row = (
		frappe.db.get_value(store.DOCTYPE, subdomain, ["seats", "paid_until"], as_dict=True)
		if subdomain
		else None
	)
	return {
		"address": f"https://{validate.derived_domain(subdomain)}" if subdomain else "",
		"seats": (row.seats if row else 0) or 0,
		"paid_until": plan.local(row.paid_until) if row and row.paid_until else None,
	}


def deliver(order: str) -> str:
	"""Send the mail. Returns sent | skipped | failed. Only for a new licence that is done; the address is the frozen one."""
	row = frappe.db.get_value(
		"Sales Order", order, [cart.STATE, cart.ACTION, cart.ADMIN_EMAIL, "language"], as_dict=True
	)
	if not row or row[cart.STATE] != "done" or row[cart.ACTION] != cart.UPDATE_LICENCE:
		return "skipped"
	address = row[cart.ADMIN_EMAIL] or ""
	if not validate.admin_email_valid(address):
		return "skipped"
	previous = frappe.local.lang
	frappe.local.lang = row.language or previous
	try:
		doc = frappe.get_doc("Sales Order", order)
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
	except Exception as error:  # noqa: BLE001 - a mail that is not sent must not touch the order
		frappe.log_error(
			title="The mail that the licence is updated was not sent",
			message=f"{order}: {type(error).__name__}",
			reference_doctype="Sales Order",
			reference_name=order,
		)
		return "failed"
	finally:
		frappe.local.lang = previous
	return "sent"
