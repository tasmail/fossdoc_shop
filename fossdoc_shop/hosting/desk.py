"""The methods of the desk page "Hosting hand-over" (plan 4.4, Manual): the orders by state, the package of an order to
copy or download, and the owner's marks. System Manager only: the page holds personal data (the administrator
e-mail is in the init file). Nothing here is open to a customer, and nothing is written to a log.
"""

import frappe
from frappe import _

from fossdoc_shop.hosting import cart, handover, package, ready_mail, state, store, transport

ROLE = "System Manager"
NOT_HANDED_OVER_MINUTES = 15  # the retry job runs every 5 minutes: a paid order that is older is flagged
ORDER = (
	"paid",
	"handing_over",
	"handed_over",
	"started",
	"unknown",
	"failed",
	"refused",
	"name_lost",
	"done",
)
MARKS = ("started", "done", "refused", "failed")
FILES = ("licence", "init")


def only_owner():
	"""The role is checked here and not with `frappe.only_for`, which lets everything pass while the tests run."""
	if ROLE not in frappe.get_roles():
		raise frappe.PermissionError


WAITING_FOR_PACKAGE = ("paid", "handing_over", "handed_over", "started")


def attention(row, at, limit_hours: int, tags_missing: bool = False) -> str | None:
	"""Why the order needs the owner (a word), or None. `row` has the state, the note, the paid time and the ready mail.
	`tags_missing`: the order is a new server and the settings hold no valid image_tag and web_tag, so the package
	has no command to run."""
	status = row.get(cart.STATE) or ""
	paid_at = row.get(cart.PAID_AT)
	if status == "done":
		return "ready_mail" if row.get(cart.READY_STATE) == "failed" else None
	if status in ("failed", "unknown", "refused", "name_lost"):
		return status  # at once: the money is taken and the customer waits for the owner's help or his own choice
	if tags_missing and status in WAITING_FOR_PACKAGE:
		return "tags_missing"
	if row.get(cart.NOTE) in ("transport_fallback", "launch_unknown"):
		return row.get(cart.NOTE)
	if paid_at is None:
		return None
	age = at - paid_at
	if status in ("paid", "handing_over") and age.total_seconds() > NOT_HANDED_OVER_MINUTES * 60:
		return "not_handed_over"
	if age.total_seconds() > limit_hours * 3600:
		return "late"
	return None


@frappe.whitelist()
def orders() -> dict:
	"""The orders of rented servers by state, the ones that need the owner first."""
	only_owner()
	config = store.settings()
	at = state.utcnow()
	rows = frappe.get_all(
		"Sales Order",
		filters={cart.STATE: ["is", "set"]},
		fields=[
			"name",
			"customer_name",
			cart.SUBDOMAIN,
			cart.STATE,
			cart.ATTEMPT,
			cart.PAID_AT,
			cart.NOTE,
			cart.INSTANCE,
			cart.READY_STATE,
		],
		order_by="creation desc",
		limit_page_length=500,
	)
	groups = {name: [] for name in ORDER}
	no_tags = not (config["image_tag"] and config["web_tag"])
	first = (
		dict(
			frappe.get_all(
				store.DOCTYPE,
				filters={
					"name": ["in", [row[cart.SUBDOMAIN] for row in rows if row[cart.SUBDOMAIN]] or [""]]
				},
				fields=["name", "first_order"],
				as_list=True,
			)
		)
		if no_tags
		else {}
	)
	for row in rows:
		# only a NEW server takes the tags of the settings; an extension takes the tags that the server runs now
		new_server = first.get(row[cart.SUBDOMAIN]) == row["name"]
		row["attention"] = attention(row, at, config["attention_hours"], no_tags and new_server)
		row[cart.PAID_AT] = str(row[cart.PAID_AT]) if row[cart.PAID_AT] else None
		groups.setdefault(row[cart.STATE], []).append(row)
	for items in groups.values():
		items.sort(key=lambda row: (not row["attention"], row[cart.PAID_AT] or ""))
	chosen, fallback = transport.get_transport(config["transport"])
	return {
		"groups": groups,
		"order": list(ORDER),
		"attention": sum(1 for items in groups.values() for row in items if row["attention"]),
		"transport": chosen.name,
		"transport_fallback": fallback,
	}


def built(order: str) -> package.Package:
	try:
		config = store.settings()
		return package.build(  # read-only: no licence is made by a page
			order, config["host"], issue=False, image_tag=config["image_tag"], web_tag=config["web_tag"]
		)
	except package.PackageError as error:
		frappe.throw(_("The package cannot be made: {0}").format(error.code), frappe.ValidationError)


@frappe.whitelist()
def get_package(order: str) -> dict:
	"""The files and the values of an order. The content of the init file is shown here, for the owner; it is the only
	place besides the download where it leaves the database."""
	only_owner()
	made = built(order)
	account = frappe.db.get_value("Sales Order", order, "contact_email")
	last_login = frappe.db.get_value("User", account, "last_login") if account else None
	return {
		"order": order,
		"action": made.action,
		"extension": made.extension,
		"department": made.department,
		"missing_tags": made.missing_tags(),
		"workflow": made.workflow_command(),
		"inputs": made.inputs(),
		"result_guide": [{"mark": mark, "text": text} for mark, text in package.RESULT_GUIDE],
		"follow_commands": list(package.FOLLOW_COMMANDS),
		"sizes": made.sizes(),
		"commands": made.commands(),
		"file_mode_note": package.FILE_MODE_NOTE,
		"init_text": made.init.decode("utf-8") if made.init is not None else None,
		"names": list(made.files()),
		# the administrator signs in with a code sent to the address: has the account ever signed in
		"account_has_signed_in": bool(last_login),
		"attempt": int(frappe.db.get_value("Sales Order", order, cart.ATTEMPT) or 0),
	}


@frappe.whitelist()
def download(order: str, name: str) -> None:
	"""One file of the package as a download."""
	only_owner()
	files = built(order).files()
	if name not in files:
		raise frappe.DoesNotExistError
	frappe.response["filename"] = name
	frappe.response["filecontent"] = files[name]
	frappe.response["type"] = "download"


@frappe.whitelist(methods=["POST"])
def mark(order: str, result: str, reason: str | None = None, attempt: int | None = None) -> bool:
	"""started | done | refused | failed, with a reason for the last two."""
	only_owner()
	if result not in MARKS:
		frappe.throw(_("Unknown mark"), frappe.ValidationError)
	moved = handover.mark(order, result, reason, int(attempt) if attempt not in (None, "") else None)
	frappe.db.commit()
	return moved


@frappe.whitelist(methods=["POST"])
def requeue(order: str) -> bool:
	only_owner()
	moved = handover.requeue(order)
	frappe.db.commit()
	return moved


@frappe.whitelist(methods=["POST"])
def set_instance(order: str, value: str = "") -> bool:
	only_owner()
	moved = handover.set_instance(order, value)
	frappe.db.commit()
	return moved


@frappe.whitelist(methods=["POST"])
def send_ready_again(order: str) -> bool:
	only_owner()
	return ready_mail.send_again(order)
