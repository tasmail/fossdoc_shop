"""The methods of the hosting reservation that the pages call. Only these are whitelisted.

`enabled` is the only one open to a guest and says one boolean. `save_cart_fields` is for a logged-in customer,
rate-limited, takes the e-mail of the administrator from the session and never from the client, keeps the validated
values on the cart Quotation (the fields of `hosting.cart`) and returns only the normalised values it kept.
"""

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import now_datetime

from fossdoc_shop.hosting import cart, namecheck, reservation, servers, store, validate

LANGUAGES = ("uk", "ru", "en")


@frappe.whitelist(allow_guest=True, methods=["GET"])
@rate_limit(limit=120, seconds=60)
def enabled() -> bool:
	"""Whether the subdomain step of the checkout is switched on (Hosting Settings, off by default)."""
	return store.settings()["enabled"]


@frappe.whitelist(methods=["POST"])
@rate_limit(limit=60, seconds=60 * 60)
def save_cart_fields(subdomain: str, org_name: str, lang: str | None = None):
	"""Validate the name and the organisation, claim or renew the reservation of the name for the customer and keep
	the values on the open cart. `lang` (uk, ru or en) is the language of the page: the messages are in it."""
	if lang in LANGUAGES:
		frappe.local.lang = lang
	config = store.settings()
	if not config["enabled"]:
		frappe.throw(_("Зараз вибрати адресу сервера не можна."), frappe.ValidationError)
	if frappe.session.user == "Guest":
		raise frappe.PermissionError
	subdomain = subdomain if isinstance(subdomain, str) else ""
	if validate.subdomain_rule(subdomain) is not None:
		frappe.throw(
			_(
				"Цю адресу не можна використати: літери a-z, цифри та дефіс (не на початку й не в кінці), від 5 до 52 символів."
			),
			frappe.ValidationError,
		)
	org_name = validate.normalise_org_name(org_name if isinstance(org_name, str) else "")
	if validate.org_name_problem(org_name):
		frappe.throw(
			_("Назва організації: від 2 до 100 символів, літери, цифри, пробіл та . , - ' \" & ( ) / №."),
			frappe.ValidationError,
		)
	verdict = namecheck.check(subdomain, config["reserved_names"])
	if verdict in (namecheck.RESERVED, namecheck.TAKEN):
		frappe.throw(_("Ця адреса недоступна. Оберіть іншу."), frappe.ValidationError)
	email = frappe.db.get_value("User", frappe.session.user, "email") or ""
	if not validate.admin_email_valid(email):
		frappe.throw(
			_(
				"Адреса пошти вашого облікового запису містить символи, які сервер не приймає (дозволені літери, цифри та . _ % + - до знака @). Зареєструйтеся з іншою адресою."
			),
			frappe.ValidationError,
		)
	quotation = cart.open_cart_quotation(frappe.session.user)
	if not quotation or not cart.quotation_has_rental(quotation):
		frappe.throw(_("У кошику немає оренди сервера."), frappe.ValidationError)
	cart.check_rental_only(cart.quotation_codes(quotation))
	cart.check_min_seats(cart.quotation_rental_qty(quotation))
	previous = frappe.db.get_value("Quotation", quotation, cart.SUBDOMAIN)
	if previous and previous != subdomain:
		# the cart's own old name ends first, so that changing the name never hits the limit of live reservations
		store.release(previous, frappe.session.user, now_datetime())
	outcome = reservation.reserve(
		store.FrappeStore(),
		account=frappe.session.user,
		subdomain=subdomain,
		org_name=org_name,
		admin_email=email,
		now=now_datetime(),
		minutes=config["minutes"],
		limit=config["limit"],
	)
	if outcome.kind == reservation.TAKEN:
		frappe.throw(_("Ця адреса недоступна. Оберіть іншу."), frappe.ValidationError)
	if outcome.kind == reservation.LIMIT:
		frappe.throw(
			_("Ви вже зарезервували максимальну кількість адрес. Завершіть замовлення або зачекайте."),
			frappe.ValidationError,
		)
	# a lookup that failed does not reject the name: the owner is told (Hosted Domain.dns_check)
	store.set_dns_check(subdomain, verdict == namecheck.UNKNOWN)
	# the admin e-mail is the one of the session user, read above; never a value of the request
	frappe.db.set_value(
		"Quotation",
		quotation,
		{
			cart.SUBDOMAIN: subdomain,
			cart.ORG_NAME: org_name,
			cart.ADMIN_EMAIL: email,
			cart.ACTION: cart.DEPLOY,  # a new server, whatever the cart held before
			cart.KIND: "",
		},
		update_modified=False,
	)
	frappe.db.commit()
	return {"subdomain": subdomain, "org_name": org_name, "expires_at": str(outcome.expires_at)}


@frappe.whitelist(methods=["POST"])
@rate_limit(limit=30, seconds=60 * 60)
def choose_name(sales_order: str, subdomain: str, lang: str | None = None):
	"""The customer of a paid order whose name was lost, or refused by the host, picks another one. Only a user who may
	read the order (the rule of the portal pages) can do it, and only for an order that waits for a name."""
	from erpnext.controllers.website_list_for_contact import has_website_permission

	from fossdoc_shop.hosting import handover

	if lang in LANGUAGES:
		frappe.local.lang = lang
	if (
		frappe.session.user == "Guest"
		or not isinstance(sales_order, str)
		or not frappe.db.exists("Sales Order", sales_order)
	):
		raise frappe.PermissionError
	if not has_website_permission(frappe.get_doc("Sales Order", sales_order), "read", frappe.session.user):
		raise frappe.PermissionError
	subdomain = subdomain if isinstance(subdomain, str) else ""
	if handover.choose_name(sales_order, subdomain) == "taken":
		frappe.throw(_("Ця адреса недоступна. Оберіть іншу."), frappe.ValidationError)
	return {"subdomain": subdomain}


@frappe.whitelist(methods=["GET"])
@rate_limit(limit=120, seconds=60)
def my_servers():
	"""The servers of the logged-in customer (the page "Мої сервери" and the two links of the cart). Only the account of
	the session: a guest has nothing, and nothing in the request chooses whose servers they are."""
	if frappe.session.user == "Guest":
		raise frappe.PermissionError
	return {"enabled": store.settings()["enabled"], "servers": servers.rows_of(frappe.session.user)}


@frappe.whitelist(methods=["POST"])
@rate_limit(limit=60, seconds=60 * 60)
def save_cart_topup(subdomain: str, kind: str = "renew", seats: int = 0, lang: str | None = None):
	"""The open cart becomes one payment for a server of the customer: `kind` is `renew` (one more month, ALL the seats the
	server has) or `seats` (`seats` added seats for one month). The server decides the line, the front end does not compute
	a quantity: the answer says which rental line the cart must hold (`line`: the item and the quantity, `amount`: the sum).
	When the cart already holds exactly that one rental line it is made the order of the server (`cart: true`: its fields are
	the server's name and firm, the kind, the customer's e-mail; no name is reserved, no firm is asked for); otherwise
	`cart: false` and the front end puts the line into the cart (a cart with another rental quantity gets this one) and calls
	the method again. A cart with any other line is refused, one new payment of a server is on its way at a time. A renewal that is
	already open as an order (made by the payment reminders or earlier) is not made again: the answer names it (`order`)."""
	if lang in LANGUAGES:
		frappe.local.lang = lang
	if not store.settings()["enabled"]:
		frappe.throw(_("Зараз вибрати адресу сервера не можна."), frappe.ValidationError)
	if frappe.session.user == "Guest":
		raise frappe.PermissionError
	server = servers.owned(subdomain if isinstance(subdomain, str) else "", frappe.session.user)
	if not server:
		frappe.throw(
			_("Ця адреса недоступна. Оберіть іншу."), frappe.ValidationError
		)  # the same answer for any other name
	problem = servers.topup_problem(server)
	if problem:
		frappe.throw(servers.problem_text(problem), frappe.ValidationError)
	if kind not in cart.KINDS:
		frappe.throw(servers.problem_text("state"), frappe.ValidationError)
	try:
		added = int(seats or 0)
	except (TypeError, ValueError):
		added = 0
	qty = int(server.seats or 0) if kind == "renew" else added
	problem = servers.kind_problem(server, kind, qty)
	if problem:
		frappe.throw(servers.problem_text(problem), frappe.ValidationError)
	rate, currency = servers.price()
	answer = {
		"subdomain": server.name,
		"kind": kind,
		"line": {"item_code": cart.RENTAL_ITEM, "qty": qty},
		"price": rate,
		"currency": currency,
		"amount": round(rate * qty, 2) if rate else None,
		"cart": False,
	}
	opened = servers.open_renewal(server.name) if kind == "renew" else None
	if opened:
		return {
			**answer,
			"order": opened,
		}  # one open renewal per server: the customer goes to it, nothing is put into the cart
	quotation = cart.open_cart_quotation(frappe.session.user)
	if not quotation or not cart.quotation_has_rental(quotation):
		return answer
	cart.check_rental_only(cart.quotation_codes(quotation))
	if (
		cart.quotation_rental_qty(quotation) != qty
		or cart.quotation_codes(quotation).count(cart.RENTAL_ITEM) != 1
	):
		return answer  # the front end puts the line that the server says
	previous = frappe.db.get_value("Quotation", quotation, cart.SUBDOMAIN)
	if previous and previous != server.name:
		store.release(
			previous, frappe.session.user, now_datetime()
		)  # the name of a new server that the cart held ends
	email = frappe.db.get_value("User", frappe.session.user, "email") or frappe.session.user
	frappe.db.set_value(
		"Quotation",
		quotation,
		{
			cart.SUBDOMAIN: server.name,
			cart.ORG_NAME: server.org_name,
			cart.ADMIN_EMAIL: email,
			cart.ACTION: cart.UPDATE_LICENCE,
			cart.KIND: kind,
		},
		update_modified=False,
	)
	frappe.db.commit()
	return {**answer, "cart": True}


@frappe.whitelist(methods=["POST"])
@rate_limit(limit=60, seconds=60 * 60)
def clear_cart_marker():
	"""The calculator calls it before it puts a NEW server into the cart: a cart that still holds the payment for a server of
	the customer (`save_cart_topup`) loses that marker, so the new server is never taken for added seats. Only the open cart
	of the session user; nothing in the request chooses the cart. Does nothing for a cart without the marker."""
	if frappe.session.user == "Guest":
		raise frappe.PermissionError
	quotation = cart.open_cart_quotation(frappe.session.user)
	cleared = bool(quotation) and cart.clear_marker(quotation)
	if cleared:
		frappe.db.commit()
	return {"cleared": cleared}
