"""The Automatic transport (plan 4.4, handover section 1b to 3): a paid order goes to the hosting by itself.

The order (the domain, the licence the shop made, the buyer's e-mail) is encrypted to the public key of the host and
passed as ONE input of the workflow `deploy-tenant`; nobody copies a file by hand. A job then follows the run of the
workflow: a good end is the order `done` (the HOST mails the buyer, the shop sends nothing) and the run is deleted so
that the encrypted order does not stay at GitHub; a bad end or no end in 30 minutes is a note to the owner (the run is
kept for the diagnosis) and a button "Повторити" on the Desk page.

What never happens here: the token, the licence, the blob or the whole e-mail of the buyer in a log, an error, a comment
or a mail (the e-mail is masked as `a***@domain`); a second dispatch of the same order by itself (the claim of the
hand-over decides who sends, and a dispatch is claimed once more in `hosting_run_state`); an update of a licence that
was sent before is never sent again.

The workflow action is a parameter (`deploy` for a new server, `update-licence` for a top-up, which has no e-mail and is
built by the next step); the code of the poll and of the delete is the same for both.
"""

import base64
import json
import time
from datetime import timedelta
from xml.etree import ElementTree

import frappe

from fossdoc_shop.hosting import cart, github, package, state, store, transport, validate

MAX_LICENCE = (
	32 * 1024
)  # decoded: one input of a dispatch is at most 65,535 characters and the content is encoded twice
MAX_BLOB = 65000
LOCALIZATION = "uk-UA"
RUN_TIMEOUT_MINUTES = 30
POLL_LEASE_SECONDS = 120  # a runner of the poll job owns a run this long before another may look at it
POLL_AGAIN_SECONDS = 30
FIND_TRIES = 3
FIND_PAUSE = 2
# the waits between the tries to delete a run: five tries, all inside 24 hours
DELETE_DELAYS = (60, 300, 1800, 7200, 21600)
DELETE_LIMIT_HOURS = 24
ACTIVE_RUN_STATES = ("searching", "queued", "in_progress")
# how a test replaces the client of GitHub and the sleep; None = the real ones
client_factory = None
sleep = time.sleep


# --- the order (pure) ---------------------------------------------------------------------------------------------


def valid_public_key(key: str) -> bool:
	try:
		import pyrage

		pyrage.x25519.Recipient.from_str(key)
	except Exception:  # noqa: BLE001 - any failure to read the key is "not a key"
		return False
	return True


def run_name(action: str, domain: str, order_ref: str) -> str:
	"""The name that the workflow gives its run: `deploy-tenant PRODUCTION <action> <domain> <order_ref>`."""
	return f"deploy-tenant PRODUCTION {action} {domain} {order_ref}"


def licence_problem(licence: bytes) -> str | None:
	"""A word when the shop must not send this licence, None when it may. The host reads the language of a tenant once,
	from `Info/Localization`, and cannot change it later."""
	if not licence or len(licence) > MAX_LICENCE:
		return "licence_size"
	try:
		root = ElementTree.fromstring(licence.removeprefix(b"\xef\xbb\xbf"))
	except ElementTree.ParseError:
		return "licence_xml"
	for info in root.iter():
		if info.tag.rsplit("}", 1)[-1] == "Info":
			for child in info:
				if (
					child.tag.rsplit("}", 1)[-1] == "Localization"
					and (child.text or "").strip() == LOCALIZATION
				):
					return None
	return "localization"


def build_order(pack, admin_email: str | None) -> dict:
	"""The JSON of section 1b with exactly its keys; `admin_email` is for a deploy only."""
	order = {
		"v": 1,
		"order": pack.order_ref,
		"domain": pack.domain,
		"licence_name": f"{pack.order_ref}.xml",
		"licence_b64": base64.b64encode(pack.licence).decode("ascii"),
	}
	if pack.action == package.DEPLOY:
		order["admin_email"] = admin_email
	return order


def encrypt(order: dict, public_key: str) -> str:
	"""age to the public key of the host, then base64: the value of the input `order`."""
	import pyrage

	recipient = pyrage.x25519.Recipient.from_str(public_key)
	data = json.dumps(order, separators=(",", ":"), ensure_ascii=True).encode("ascii")
	return base64.b64encode(pyrage.encrypt(data, [recipient])).decode("ascii")


def mask_email(address: str) -> str:
	"""`a***@domain`: the way the host shows an address too."""
	local, _, domain = (address or "").partition("@")
	return f"{local[:1]}***@{domain}" if domain else "***"


def admin_email_of(pack) -> str | None:
	if pack.init is None:
		return None
	value = json.loads(pack.init.decode("utf-8")).get("admin_email")
	return value if isinstance(value, str) else None


def problem_of(pack, config: dict) -> str | None:
	"""Why the order must not be sent (a word), or None. Nothing is sent and the order is marked for the owner."""
	if not package.ORDER_REF.fullmatch(pack.order_ref or ""):
		return "order_ref"
	found = licence_problem(pack.licence)
	if found:
		return found
	if pack.action == package.DEPLOY and not validate.admin_email_valid(admin_email_of(pack) or ""):
		return "admin_email"
	if not valid_public_key(config["order_public_key"]):
		return "public_key"
	return None


# --- the settings -------------------------------------------------------------------------------------------------


def token() -> str:
	"""The token of the hosting, read only here and only to put into a header."""
	return frappe.get_single("Hosting Settings").get_password("hosting_token", raise_exception=False) or ""


def make_client(config: dict | None = None):
	if client_factory:
		return client_factory()
	config = config or store.settings()
	return github.Client(token(), config["host_repository"], config["host_workflow"])


def configured(config: dict | None = None) -> bool:
	"""Whether the automatic way can work at all: a token and a good key."""
	config = config or store.settings()
	return bool(client_factory or token()) and valid_public_key(config["order_public_key"])


# --- the fields of the order --------------------------------------------------------------------------------------


def values(order: str) -> dict:
	return frappe.db.get_value(
		"Sales Order",
		order,
		[
			cart.STATE,
			cart.ATTEMPT,
			cart.SUBDOMAIN,
			cart.RUN_ID,
			cart.RUN_URL,
			cart.RUN_STATE,
			cart.RUN_AT,
			cart.POLL_AT,
			cart.DISPATCHES,
			cart.DELETE_ATTEMPTS,
		],
		as_dict=True,
	)


def put(order: str, fields: dict) -> None:
	"""Write run fields (code names only) with one UPDATE."""
	assert set(fields) <= set(cart.CONTROL_FIELDS), fields
	frappe.db.sql(
		"UPDATE `tabSales Order` SET "
		+ ", ".join(f"`{name}` = %({name})s" for name in fields)
		+ " WHERE name = %(order)s",
		{**fields, "order": order},
	)


def after(seconds: int, at=None):
	return (at or state.now()) + timedelta(seconds=seconds)


# --- the transport ------------------------------------------------------------------------------------------------


class AutomaticTransport(transport.Transport):
	name = "automatic"
	launches = True

	def __init__(self, client=None):
		self._client = client

	@property
	def client(self):
		if self._client is None:
			self._client = make_client()
		return self._client

	def prepare(self, pack) -> transport.Result:
		"""Nothing is put anywhere: the order is checked, and what the host would refuse is found here, before a dispatch."""
		if not configured():
			return transport.Result(transport.UNKNOWN, "not_configured")
		found = problem_of(pack, store.settings())
		return (
			transport.Result(transport.UNKNOWN, found) if found else transport.Result(transport.OK, "checked")
		)

	def launch(self, pack) -> transport.Result:
		"""Send the order once. Returns OK (sent, or sent before), FAILED (the host refused clearly: nothing was
		started), UNKNOWN (maybe sent: never sent again, the job finds the run by its name)."""
		order = pack.order_ref
		row = values(order)
		if row[cart.RUN_ID] or row[cart.RUN_STATE]:
			return transport.Result(transport.OK, "already_sent")  # idempotent: one order, one dispatch
		if pack.extension and int(row[cart.DISPATCHES] or 0) > 0:
			return transport.Result(
				transport.UNKNOWN, "no_resend_update"
			)  # an old update must never be installed again
		if not self._claim(order):
			return transport.Result(transport.OK, "already_sent")
		config = store.settings()
		try:
			blob = encrypt(build_order(pack, admin_email_of(pack)), config["order_public_key"])
		except Exception:  # noqa: BLE001 - nothing was sent; the reason is a word, never the exception text
			self._release(order)
			return transport.Result(transport.UNKNOWN, "encrypt")
		if len(blob) > MAX_BLOB:
			self._release(order)
			return transport.Result(transport.UNKNOWN, "blob_size")
		inputs = {
			"action": pack.action,
			"domain": pack.domain,
			"licence_file": f"{order}.xml",
			"order_ref": order,
			"order": blob,
		}
		try:
			run_id, run_url = self.client.dispatch(inputs)
		except github.GitHubError as error:
			return self._after_error(order, error)
		if not run_id:
			found = self._find(pack)
			run_id, run_url = found if found else (None, None)
		self._store_run(order, run_id, run_url)
		return transport.Result(transport.OK, "dispatched")

	def _claim(self, order: str) -> bool:
		"""The second guard (the first is the claim of the hand-over): only the caller that changes the empty state sends."""
		frappe.db.sql(
			"UPDATE `tabSales Order` SET hosting_run_state = 'dispatching', hosting_run_at = %s,"
			" hosting_dispatches = IFNULL(hosting_dispatches, 0) + 1"
			" WHERE name = %s AND IFNULL(hosting_run_state, '') = '' AND IFNULL(hosting_run_id, '') = ''",
			(state.now(), order),
		)
		moved = state.changed() == 1
		frappe.db.commit()  # visible to the other runner before the call goes out
		return moved

	def _release(self, order: str) -> None:
		put(order, {cart.RUN_STATE: None, cart.RUN_AT: None})
		frappe.db.sql(
			"UPDATE `tabSales Order` SET hosting_dispatches = GREATEST(IFNULL(hosting_dispatches, 1) - 1, 0) WHERE name = %s",
			(order,),
		)
		frappe.db.commit()

	def _after_error(self, order: str, error: github.GitHubError) -> transport.Result:
		code = f"http_{error.status}" if error.status else "no_answer"
		if error.clear:
			self._release(order)  # nothing was started: it may be tried again
			return transport.Result(transport.FAILED, code)
		# no answer or a server error: the run may exist. Never sent again; the job looks for it by its name
		put(order, {cart.RUN_STATE: "searching", cart.POLL_AT: after(POLL_AGAIN_SECONDS)})
		frappe.db.commit()
		return transport.Result(transport.UNKNOWN, code)

	def _find(self, pack):
		"""A few tries to find the run of a bare 204 by its name (GitHub makes it a moment later)."""
		name = run_name(pack.action, pack.domain, pack.order_ref)
		for attempt in range(FIND_TRIES):
			if attempt:
				sleep(FIND_PAUSE)
			try:
				found = self.client.find_run(name)
			except github.GitHubError:
				return None
			if found:
				return found
		return None

	def _store_run(self, order: str, run_id, run_url) -> None:
		put(
			order,
			{
				cart.RUN_ID: run_id,
				cart.RUN_URL: run_url,
				cart.RUN_STATE: "queued" if run_id else "searching",
				cart.POLL_AT: after(POLL_AGAIN_SECONDS),
			},
		)
		frappe.db.commit()

	def status(self, pack) -> transport.Result:
		row = values(pack.order_ref)
		return transport.Result(
			transport.OK, row[cart.RUN_STATE] or "", state=row[cart.RUN_STATE] or transport.UNKNOWN
		)


# --- the job that follows the runs ----------------------------------------------------------------------------------


def poll(at=None) -> dict:
	"""Every minute: look at the runs that are due, delete the runs of the orders that are done. A run is taken by one
	job only (the lease in `hosting_poll_at`)."""
	at = at or state.now()
	rows = frappe.db.sql(
		"SELECT name, hosting_poll_at FROM `tabSales Order` WHERE hosting_poll_at IS NOT NULL AND hosting_poll_at <= %s"
		" AND hosting_run_state IN %s LIMIT 100",
		(at, (*ACTIVE_RUN_STATES, "success")),
		as_dict=True,
	)
	result = {"looked": 0, "deleted": 0, "ended": 0}
	if not rows or not (configured()):
		return result
	client = make_client()
	for row in rows:
		frappe.db.sql(
			"UPDATE `tabSales Order` SET hosting_poll_at = %s WHERE name = %s AND hosting_poll_at = %s",
			(after(POLL_LEASE_SECONDS, at), row.name, row.hosting_poll_at),
		)
		taken = state.changed() == 1
		frappe.db.commit()
		if not taken:
			continue
		try:
			kind = _follow(row.name, client, at)
		except Exception as error:  # noqa: BLE001 - one bad order never stops the others
			frappe.db.rollback()
			from fossdoc_shop.hosting import handover

			handover.log("The run of the hosting could not be followed", row.name, error)
			continue
		frappe.db.commit()
		if kind in result:
			result[kind] += 1
		result["looked"] += 1
	return result


def _follow(order: str, client, at) -> str:
	row = values(order)
	if row[cart.RUN_STATE] == "success":
		return "deleted" if _delete(order, row, client, at) else "looked"
	if row[cart.STATE] not in ("handed_over", "started"):
		put(order, {cart.POLL_AT: None})  # the order moved on by itself (the owner's mark): nothing to follow
		return "looked"
	late = row[cart.RUN_AT] and at - row[cart.RUN_AT] > timedelta(minutes=RUN_TIMEOUT_MINUTES)
	try:
		if not row[cart.RUN_ID]:
			found = client.find_run(run_name(_action_of(order), row[cart.SUBDOMAIN] + ".fossdoc.com", order))
			if found:
				put(order, {cart.RUN_ID: found[0], cart.RUN_URL: found[1], cart.RUN_STATE: "queued"})
				row = values(order)
			else:
				return _wait_or_review(order, row, late, at=at)
		status, conclusion = client.get_run(row[cart.RUN_ID])
	except github.GitHubError as error:
		return _wait_or_review(order, row, late, f"http_{error.status}" if error.status else "no_answer", at)
	if status != "completed":
		put(order, {cart.RUN_STATE: "in_progress" if status == "in_progress" else "queued"})
		return _wait_or_review(order, values(order), late, at=at)
	from fossdoc_shop.hosting import handover

	attempt = int(row[cart.ATTEMPT] or 0)
	if conclusion == "success":
		put(order, {cart.RUN_STATE: "success", cart.POLL_AT: at, cart.DELETE_ATTEMPTS: 0})
		handover.apply_result(order, handover.DONE, attempt)
		_delete(
			order, values(order), client, at
		)  # the first try at once; the job goes on with it if it fails
		return "ended"
	put(order, {cart.RUN_STATE: "failure", cart.POLL_AT: None})
	handover.apply_result(order, handover.FAILED, attempt, reason="run_failed")
	notify_review(order, "run_failed")
	return "ended"


def _action_of(order: str) -> str:
	"""The action of the order's run: update-licence for the order of a name that is already deployed."""
	subdomain = frappe.db.get_value("Sales Order", order, cart.SUBDOMAIN)
	first = frappe.db.get_value(store.DOCTYPE, subdomain, "first_order") if subdomain else None
	return package.UPDATE_LICENCE if first and first != order else package.DEPLOY


def _wait_or_review(order: str, row, late, note: str | None = None, at=None) -> str:
	"""The run has not ended: look again soon, or after 30 minutes hand the order to the owner (the run is kept)."""
	from fossdoc_shop.hosting import handover

	if not late:
		put(order, {cart.POLL_AT: after(POLL_AGAIN_SECONDS, at)})
		return "looked"
	put(order, {cart.RUN_STATE: "needs_review", cart.POLL_AT: None})
	handover.apply_result(order, handover.UNKNOWN, int(row[cart.ATTEMPT] or 0), reason=note or "run_timeout")
	notify_review(order, note or "run_timeout")
	return "ended"


def _delete(order: str, row, client, at) -> bool:
	"""One try to delete the run of a finished order (five tries in 24 hours at most). True when it is gone."""
	tries = int(row[cart.DELETE_ATTEMPTS] or 0) + 1
	try:
		client.delete_run(row[cart.RUN_ID])
	except github.GitHubError:
		over = tries >= len(DELETE_DELAYS) or (
			row[cart.RUN_AT] and at - row[cart.RUN_AT] > timedelta(hours=DELETE_LIMIT_HOURS)
		)
		if over:
			put(order, {cart.RUN_STATE: "delete_failed", cart.POLL_AT: None, cart.DELETE_ATTEMPTS: tries})
		else:
			put(order, {cart.DELETE_ATTEMPTS: tries, cart.POLL_AT: after(DELETE_DELAYS[tries - 1], at)})
		return False
	put(order, {cart.RUN_STATE: "deleted", cart.POLL_AT: None, cart.DELETE_ATTEMPTS: tries})
	return True


# --- the note to the owner ------------------------------------------------------------------------------------------


def review_text(order: str, reason: str) -> tuple[str, str]:
	"""The subject and the body of the note: the order, the name, the reason word, the page of the run and the masked
	address. No licence, no blob, no token, no whole e-mail."""
	row = values(order)
	email = frappe.db.get_value("Sales Order", order, cart.ADMIN_EMAIL) or ""
	domain = validate.derived_domain(row[cart.SUBDOMAIN]) if row[cart.SUBDOMAIN] else ""
	lines = [
		f"Order: {order}",
		f"Server: {domain}",
		f"Reason: {reason}",
		f"Run: {row[cart.RUN_URL] or 'none'}",
		f"Buyer: {mask_email(email)}",
		"The run is kept at GitHub. Look at it, then press the button on the Hosting hand-over page.",
	]
	return f"FossDoc shop: the server of order {order} needs a look", "\n".join(lines)


def notify_review(order: str, reason: str) -> None:
	"""One mail to the failure address; a mail that cannot be sent never breaks the hand-over."""
	address = store.settings()["failure_mail"]
	if not address:
		return
	try:
		subject, body = review_text(order, reason)
		frappe.sendmail(recipients=[address], subject=subject, message=body.replace("\n", "<br>"), now=False)
	except Exception as error:  # noqa: BLE001
		from fossdoc_shop.hosting import handover

		handover.log("The note about a server order was not sent", order, error)
