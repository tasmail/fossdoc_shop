"""The hosting fields of the cart and of the order (plan M2): the custom fields, the cart Quotation that holds the
chosen values, and the server checks of the Sales Order.

The fields are the same on both documents and are NOT `no_copy`, so the standard mapper of Frappe copies them from
the Quotation to the Sales Order (no hook does it; `tests/test_hosting_cart.py` proves it).

The check of the Sales Order is deliberately narrow. It runs only for an order that comes from the cart (order type
"Shopping Cart"), holds the rental item and is placed while `Hosting Settings.enabled` is on; a manual order, an old
order or an order with other items is never touched. It only READS: the reservation is made by `save_cart_fields`
(`reservation.reserve` commits and so must not run inside a document event).
"""

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.utils import now_datetime

from fossdoc_shop.hosting import store, validate

RENTAL_ITEM = "FD-RENT-SEAT"  # the item of the cloud rental (the calculator sells it as qty = seats)
LATE_FEE_ITEM = "FD-SRV-LATEFEE"  # the fee of a late payment (a neutral FD-SRV- line: the plan and the licence do not see it)
LATE_FEE_NAME = "Надбавка за прострочену оплату"
CART_ORDER_TYPE = "Shopping Cart"  # the order type that Webshop gives to the Quotation and the Sales Order

SUBDOMAIN = "hosting_subdomain"
ORG_NAME = "hosting_org_name"
ADMIN_EMAIL = "hosting_admin_email"
STATE = "hosting_state"
ACTION = (
	"hosting_action"  # "" or deploy: a new server; update-licence: a new licence of a server the account owns
)
DEPLOY, UPDATE_LICENCE = "deploy", "update-licence"
KIND = "hosting_kind"  # of an update-licence order: renew (one more month, the same seats) or seats (added seats)
KINDS = ("renew", "seats")
# every hosting field of an order: all of them are frozen once a Payment Request exists
FIELDS = (SUBDOMAIN, ORG_NAME, ADMIN_EMAIL, STATE, ACTION, KIND)
STATES = (
	"paid",
	"handing_over",
	"handed_over",
	"started",
	"done",
	"name_lost",
	"refused",
	"failed",
	"unknown",
)

# The fields that only the app moves (always with a database update, never with a save of the document) and that
# only the Sales Order has. A stale copy of the document that is saved later must not write an old value back
# (a lease, an attempt number), so `freeze` puts the stored value back into the document.
INSTANCE = "hosting_instance"  # "", suspended or removed: the owner's marks about a server that is done
ATTEMPT = "hosting_attempt"
LEASE = "hosting_lease_until"
PAID_AT = "hosting_paid_at"  # the moment of the payment, UTC (the rental licence counts its term from it)
NOTE = "hosting_note"  # the last reason of a failure or of the owner's mark: a code or a short text, no addresses
# the run of the automatic transport (the workflow run at the hosting that makes this order's server)
SEATS_AFTER = "hosting_seats_after"  # the seats of the server after this order (kept, so the history needs no recomputing)
ANCHOR_DAY = "hosting_anchor_day"  # the day of the month of every end of the paid period (the first paid day)
PAID_UNTIL = "hosting_paid_until"  # the end of the paid period after this order: what the customer sees
RUN_ID = "hosting_run_id"
OLD_RUN_ID = "hosting_old_run_id"  # the run of the earlier send of the order (kept at GitHub), never taken for the new one
RUN_URL = "hosting_run_url"  # the page of the run at GitHub: no secret in it
RUN_STATE = "hosting_run_state"
RUN_AT = "hosting_run_at"  # when the dispatch was claimed: the 30 minutes of the run count from it
POLL_AT = "hosting_poll_at"  # when the poll job looks at the run (or tries to delete it) next
DISPATCHES = "hosting_dispatches"  # how many times the order was sent to the host
DELETE_ATTEMPTS = "hosting_delete_attempts"
REMIND_COUNT = "hosting_remind_count"  # the payment reminders sent for this order (hosting/reminders.py); 1 is the first, never with a fee
REMIND_AT = "hosting_remind_at"  # when the last reminder was made, UTC (the clock of the job)
RUN_STATES = (
	"dispatching",  # the claim is made, the call is going out
	"searching",  # sent, the run is not known yet: the poll job finds it by its name
	"queued",
	"in_progress",
	"success",  # finished well; the run is still at GitHub and is deleted next
	"deleted",
	"delete_failed",  # the run could not be deleted in time: the owner deletes it
	"failure",  # finished badly: the run is kept, the owner looks at it
	"needs_review",  # no end in 30 minutes: the run is kept, the owner looks at it
)
INSTANCES = ("suspended", "removed")
CONTROL_FIELDS = (
	INSTANCE,
	ATTEMPT,
	LEASE,
	PAID_AT,
	NOTE,
	SEATS_AFTER,
	PAID_UNTIL,
	ANCHOR_DAY,
	RUN_ID,
	OLD_RUN_ID,
	RUN_URL,
	RUN_STATE,
	RUN_AT,
	POLL_AT,
	DISPATCHES,
	DELETE_ATTEMPTS,
	REMIND_COUNT,
	REMIND_AT,
)


def ensure_fields():
	"""The same custom fields on the Quotation and the Sales Order (created again by every migrate; idempotent)."""
	fields = [
		{
			"fieldname": "hosting_section",
			"fieldtype": "Section Break",
			"label": "Server hosting",
			"insert_after": "order_type",
			"collapsible": 1,
		},
		{
			"fieldname": SUBDOMAIN,
			"fieldtype": "Link",
			"options": "Hosted Domain",
			"label": "Server address",
			"insert_after": "hosting_section",
			"read_only": 1,
			"description": "The first label of <name>.fossdoc.com; the name is held for the order in Hosted Domain.",
		},
		{
			"fieldname": ORG_NAME,
			"fieldtype": "Data",
			"label": "Organisation name in the system",
			"insert_after": SUBDOMAIN,
			"read_only": 1,
		},
		{
			"fieldname": "hosting_column",
			"fieldtype": "Column Break",
			"insert_after": ORG_NAME,
		},
		{
			"fieldname": ADMIN_EMAIL,
			"fieldtype": "Data",
			"options": "Email",
			"label": "Administrator e-mail",
			"insert_after": "hosting_column",
			"read_only": 1,
			"description": "Set by the server from the account that checks out; personal data.",
		},
		{
			"fieldname": STATE,
			"fieldtype": "Select",
			"options": "\n" + "\n".join(STATES),
			"label": "Hosting state",
			"insert_after": ADMIN_EMAIL,
			"read_only": 1,
		},
		{
			"fieldname": ACTION,
			"fieldtype": "Select",
			"options": f"\n{DEPLOY}\n{UPDATE_LICENCE}",
			"label": "Hosting action",
			"insert_after": STATE,
			"read_only": 1,
			"description": "update-licence: the order is a new licence (one more month, or more seats) of the server named in Server address.",
		},
		{
			"fieldname": KIND,
			"fieldtype": "Select",
			"options": "\n" + "\n".join(KINDS),
			"label": "Hosting order kind",
			"insert_after": ACTION,
			"read_only": 1,
			"description": "renew: one more month with the same seats; seats: added seats for one month.",
		},
	]
	control = [
		{
			"fieldname": "hosting_control_section",
			"fieldtype": "Section Break",
			"label": "Server hand-over",
			"insert_after": KIND,
			"collapsible": 1,
		},
		{
			"fieldname": INSTANCE,
			"fieldtype": "Select",
			"options": "\n" + "\n".join(INSTANCES),
			"label": "Server marked as",
			"insert_after": "hosting_control_section",
			"read_only": 1,
			"description": "Set by the owner on the hand-over page for a server that is done.",
		},
		{
			"fieldname": ATTEMPT,
			"fieldtype": "Int",
			"label": "Hand-over attempt",
			"insert_after": INSTANCE,
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": LEASE,
			"fieldtype": "Datetime",
			"label": "Hand-over lease until",
			"insert_after": ATTEMPT,
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": PAID_AT,
			"fieldtype": "Datetime",
			"label": "Paid at (UTC)",
			"insert_after": LEASE,
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": "hosting_control_column",
			"fieldtype": "Column Break",
			"insert_after": PAID_AT,
		},
		{
			"fieldname": NOTE,
			"fieldtype": "Small Text",
			"label": "Hand-over note",
			"insert_after": "hosting_control_column",
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": SEATS_AFTER,
			"fieldtype": "Int",
			"label": "Seats of the server after this order",
			"insert_after": NOTE,
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": PAID_UNTIL,
			"fieldtype": "Datetime",
			"label": "Paid until after this order",
			"insert_after": SEATS_AFTER,
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": ANCHOR_DAY,
			"fieldtype": "Int",
			"label": "Day of the month of the paid end",
			"insert_after": PAID_UNTIL,
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": RUN_STATE,
			"fieldtype": "Select",
			"options": "\n" + "\n".join(RUN_STATES),
			"label": "Hosting run state",
			"insert_after": ANCHOR_DAY,
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": RUN_ID,
			"fieldtype": "Data",
			"label": "Hosting run id",
			"insert_after": RUN_STATE,
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": OLD_RUN_ID,
			"fieldtype": "Data",
			"label": "Hosting run id of the earlier send",
			"insert_after": RUN_ID,
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": RUN_URL,
			"fieldtype": "Data",
			"label": "Hosting run page",
			"options": "URL",
			"insert_after": OLD_RUN_ID,
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": RUN_AT,
			"fieldtype": "Datetime",
			"label": "Hosting run started at",
			"insert_after": RUN_URL,
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": POLL_AT,
			"fieldtype": "Datetime",
			"label": "Hosting run next look at",
			"insert_after": RUN_AT,
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": DISPATCHES,
			"fieldtype": "Int",
			"label": "Times sent to the host",
			"insert_after": POLL_AT,
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": DELETE_ATTEMPTS,
			"fieldtype": "Int",
			"label": "Tries to delete the run",
			"insert_after": DISPATCHES,
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": REMIND_COUNT,
			"fieldtype": "Int",
			"label": "Payment reminders sent",
			"insert_after": DELETE_ATTEMPTS,
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": REMIND_AT,
			"fieldtype": "Datetime",
			"label": "Last payment reminder at (UTC)",
			"insert_after": REMIND_COUNT,
			"read_only": 1,
			"no_copy": 1,
		},
	]
	create_custom_fields({"Quotation": fields, "Sales Order": [*fields, *control]})


def rental_only_text() -> str:
	return _(
		"Оренда сервера оформлюється окремим замовленням. Приберіть з кошика інші позиції і спробуйте ще раз."
	)


def codes_of(doc) -> list[str]:
	return [row.get("item_code") or "" for row in doc.get("items") or []]


def check_rental_only(codes) -> None:
	"""A rented server is ordered on its own: the licence of the rental takes only the rental item and the neutral lines,
	so an order with any other line would be paid and then could not get a licence. It is refused before the payment."""
	from fossdoc_shop import licensing

	if licensing.foreign_rental_codes(codes):
		frappe.throw(rental_only_text(), frappe.ValidationError)


MIN_SEATS = 2  # a new server has at least two seats (hosting/plan.py)


def min_seats_text() -> str:
	return _("Мінімальна кількість місць для нового сервера: 2.")


def check_min_seats(qty: int) -> None:
	"""A new server needs at least two seats and has at most `plan.MAX_SEATS`; the order and the name step of the cart refuse
	other numbers."""
	from fossdoc_shop.hosting import plan

	if qty < MIN_SEATS:
		frappe.throw(min_seats_text(), frappe.ValidationError)
	if qty > plan.MAX_SEATS:
		frappe.throw(
			_("Максимальна кількість місць на сервері: {0}.").format(plan.MAX_SEATS), frappe.ValidationError
		)


def quotation_rental_qty(name: str) -> int:
	return int(
		sum(frappe.get_all("Quotation Item", filters={"parent": name, "item_code": RENTAL_ITEM}, pluck="qty"))
	)


def quotation_codes(name: str) -> list[str]:
	return frappe.get_all("Quotation Item", filters={"parent": name}, pluck="item_code")


def is_rental_order(doc) -> bool:
	return any(row.get("item_code") == RENTAL_ITEM for row in doc.get("items") or [])


def is_hosted_order(name: str) -> bool:
	"""Whether the Sales Order is the order of a rented server: it holds a server address AND the rental line. Fields
	that stayed on a cart after the rental line was removed do not make a purchase a hosted order."""
	if not frappe.get_meta("Sales Order").has_field(SUBDOMAIN):
		return False
	if not frappe.db.get_value("Sales Order", name, SUBDOMAIN):
		return False
	return bool(frappe.db.exists("Sales Order Item", {"parent": name, "item_code": RENTAL_ITEM}))


def hosted(doc) -> bool:
	"""The same for a loaded order."""
	return bool(doc.get(SUBDOMAIN)) and is_rental_order(doc)


def clear_stale_fields(doc):
	"""A new order without the rental line holds no hosting values (they may come from a cart that had the rental).
	The name that the cart held for the account ends with them (only a reservation of the account that is not ordered:
	`store.release` changes nothing else, and it commits nothing, so it is safe inside the event)."""
	if doc.get(SUBDOMAIN) and order_account(doc):
		store.release(doc.get(SUBDOMAIN), order_account(doc), now_datetime())
	for field in (*FIELDS, *CONTROL_FIELDS):
		if doc.get(field):
			doc.set(field, None)


def lines_of(doc) -> tuple[frozenset, int]:
	"""What a payment of the cart is made of: the set of its items and the seats of the rental line."""
	rows = doc.get("items") or []
	return (
		frozenset(row.get("item_code") for row in rows),
		sum(int(row.get("qty") or 0) for row in rows if row.get("item_code") == RENTAL_ITEM),
	)


def reset_topup_marker(doc, method=None):
	"""`validate` of the Quotation: the marker of a payment for a server of the account (update-licence) belongs to the
	lines that `save_cart_topup` made. When the lines of the cart change by any other path (the calculator, the cart page)
	the marker ends, so a new server is never taken for added seats. `save_cart_topup` writes the marker with a database
	update AFTER the lines, so it never runs through here."""
	if (
		doc.is_new()
		or doc.get(ACTION) != UPDATE_LICENCE
		or not frappe.get_meta(doc.doctype).has_field(ACTION)
	):
		return
	before = doc.get_doc_before_save()
	if before and lines_of(before) != lines_of(doc):
		clear_stale_fields(doc)


def clear_marker(name: str) -> bool:
	"""End the update-licence marker of the cart Quotation `name` (and the name it held) when it carries one: the same
	clearing as the hook, kept with a database update (the lines are not touched). True when a marker was cleared."""
	doc = frappe.get_doc("Quotation", name)
	if doc.get(ACTION) != UPDATE_LICENCE:
		return False
	clear_stale_fields(doc)
	frappe.db.set_value(
		"Quotation",
		name,
		{field: doc.get(field) or "" for field in FIELDS if field != STATE},
		update_modified=False,
	)
	return True


def cart_parties(user: str) -> list[str]:
	"""The parties of the user (the Contact with his e-mail is linked to a Customer or to a Lead), as Webshop's
	`get_party` finds them: the cart of a user who was a Lead before belongs to that Lead."""
	return frappe.get_all(
		"Dynamic Link",
		filters={
			"parenttype": "Contact",
			"link_doctype": ["in", ["Customer", "Lead"]],
			"parent": ["in", frappe.get_all("Contact", filters={"email_id": user}, pluck="name") or [""]],
		},
		pluck="link_name",
	)


def open_cart_quotation(user: str) -> str | None:
	"""The open cart of the user: the Quotation that Webshop reads (`_get_cart_quotation`), or None."""
	filters = {"contact_email": user, "order_type": CART_ORDER_TYPE, "docstatus": 0}
	parties = cart_parties(user)
	if parties:
		filters["party_name"] = ["in", parties]
	found = frappe.get_all(
		"Quotation", filters=filters, order_by="modified desc", limit_page_length=1, pluck="name"
	)
	return found[0] if found else None


def quotation_has_rental(name: str) -> bool:
	return bool(frappe.db.exists("Quotation Item", {"parent": name, "item_code": RENTAL_ITEM}))


def check_order(doc, method=None):
	"""`before_validate` of the Sales Order: the freeze after a Payment Request, then the check of the placed order."""
	if not frappe.get_meta(doc.doctype).has_field(SUBDOMAIN):
		return  # the code is deployed but the fields are not made yet (before the migration): no order is touched
	freeze(doc)
	if doc.is_new() and not is_rental_order(doc):
		clear_stale_fields(doc)
	if (
		not doc.is_new()
		or doc.get("amended_from")
		or doc.get("order_type") != CART_ORDER_TYPE
		or not is_rental_order(doc)
		or not store.settings()["enabled"]
	):
		return
	check_cart_order(doc, order_account(doc))


def stored_values(name: str):
	return frappe.db.get_value("Sales Order", name, list(FIELDS), as_dict=True)


def has_payment_request(name: str) -> bool:
	"""A Payment Request of the order that is not cancelled."""
	return bool(
		frappe.db.exists(
			"Payment Request",
			{"reference_doctype": "Sales Order", "reference_name": name, "docstatus": ["<", 2]},
		)
	)


def freeze(doc):
	"""Once a Payment Request of the order exists no hosting field changes: the payer, the amount and the package that
	is handed over must stay what the customer paid for. (The app itself moves `hosting_state` later with a database
	update, which is not a save of the document.)"""
	if doc.is_new() or not doc.get("name"):
		return
	keep_control_fields(doc)
	stored = stored_values(doc.name)
	if not stored or all((doc.get(f) or "") == (stored[f] or "") for f in FIELDS):
		return
	if has_payment_request(doc.name):
		frappe.throw(
			_("Після створення запиту на оплату адресу сервера та назву організації змінити не можна."),
			frappe.ValidationError,
		)


def keep_control_fields(doc):
	"""The fields that the app moves by itself keep the stored value: the document in hand may be older than the
	last database update, and writing it back would undo a hand-over step (or send a mail twice)."""
	meta = frappe.get_meta(doc.doctype)
	if not meta.has_field(INSTANCE):
		return
	# only the fields that exist: between a code update and the migration a newer field has no column yet
	fields = [field for field in CONTROL_FIELDS if meta.has_field(field)]
	stored = frappe.db.get_value("Sales Order", doc.name, fields, as_dict=True)
	if stored:
		for field in fields:
			doc.set(field, stored[field])


def order_account(doc) -> str:
	"""The account that checks out. Webshop places the order inside `system_permissions()`, which makes the session user
	the Administrator, so the account is the one the cart was made for (`contact_email` of the Quotation, copied to the
	order); the session user only when the order has none and a real user placed it."""
	if doc.get("contact_email"):
		return doc.contact_email
	user = frappe.session.user
	return "" if user in ("Administrator", "Guest") else user


def check_cart_order(doc, user: str):
	"""The order of the cart with the rental item must hold a valid name that is still reserved for this account, a
	valid organisation name and the administrator e-mail that the server froze when the name was reserved. An order of
	the action `update-licence` holds the name of a server of the account instead (`check_topup_order`)."""
	check_rental_only(codes_of(doc))
	if doc.get(ACTION) == UPDATE_LICENCE:
		return check_topup_order(doc, user)
	check_min_seats(
		sum(int(row.get("qty") or 0) for row in doc.get("items") or [] if row.get("item_code") == RENTAL_ITEM)
	)
	subdomain = doc.get(SUBDOMAIN) or ""
	if not subdomain:
		frappe.throw(_("Оберіть адресу сервера перед оформленням замовлення."), frappe.ValidationError)
	if validate.subdomain_rule(subdomain) is not None:
		frappe.throw(
			_(
				"Цю адресу не можна використати: літери a-z, цифри та дефіс (не на початку й не в кінці), від 5 до 52 символів."
			),
			frappe.ValidationError,
		)
	org_name = validate.normalise_org_name(doc.get(ORG_NAME) or "")
	if validate.org_name_problem(org_name):
		frappe.throw(
			_("Назва організації: від 2 до 100 символів, літери, цифри, пробіл та . , - ' \" & ( ) / №."),
			frappe.ValidationError,
		)
	doc.set(ORG_NAME, org_name)
	email = doc.get(ADMIN_EMAIL) or ""
	if not validate.admin_email_valid(email):
		frappe.throw(
			_(
				"Адреса пошти вашого облікового запису містить символи, які сервер не приймає (дозволені літери, цифри та . _ % + - до знака @). Зареєструйтеся з іншою адресою."
			),
			frappe.ValidationError,
		)
	row = frappe.db.get_value(store.DOCTYPE, subdomain, ["status", "account", "admin_email"], as_dict=True)
	# An expired reservation stays valid for its own account as long as nobody took it over (the Pay button of the
	# order page has no expiry): a take-over changes `account`. A name that is ordered, a tombstone or blocked, or
	# held by another account, is not available.
	if not row or row.status != "reserved" or row.account != user:
		frappe.throw(_("Ця адреса недоступна. Оберіть іншу."), frappe.ValidationError)
	if (row.admin_email or "") != email:
		frappe.throw(
			_("Адресу сервера потрібно обрати ще раз: поверніться до кошика."), frappe.ValidationError
		)


def check_topup_order(doc, user: str):
	"""A new licence (more or fewer seats, a new term) for a server of the account: the name and the organisation are
	the server's own, never typed again, and the server must be in a state that the host accepts, with no other new
	licence on its way."""
	from fossdoc_shop.hosting import plan, servers

	subdomain = doc.get(SUBDOMAIN) or ""
	server = servers.owned(subdomain, user)
	if not server:
		frappe.throw(_("Ця адреса недоступна. Оберіть іншу."), frappe.ValidationError)
	problem = servers.topup_problem(server) or servers.kind_problem(
		server, doc.get(KIND) or "", plan.rental_qty(doc)
	)
	if problem:
		frappe.throw(servers.problem_text(problem), frappe.ValidationError)
	if doc.get(KIND) == plan.RENEW and servers.open_renewal(subdomain):
		# one open renewal per server (the payment reminders make it): a cart that waited since before is not a second one
		frappe.throw(
			_("Для цього сервера вже є замовлення на продовження. Знайдіть його в розділі «Мої сервери»."),
			frappe.ValidationError,
		)
	email = doc.get(ADMIN_EMAIL) or user
	if not validate.admin_email_valid(email):
		frappe.throw(_("Оберіть адресу сервера перед оформленням замовлення."), frappe.ValidationError)
	doc.set(ORG_NAME, server.org_name)  # the firm of the server, as it was typed once
	doc.set(ADMIN_EMAIL, email)
