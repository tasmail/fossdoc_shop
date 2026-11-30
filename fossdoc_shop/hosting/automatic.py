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
# the results of `launch` that say for certain that nothing was sent: the order is marked and the owner told
NOT_SENT = ("no_resend_update", "encrypt", "blob_size")
LOCALIZATION = "uk-UA"
RUN_TIMEOUT_MINUTES = 30
POLL_LEASE_SECONDS = 120  # a runner of the poll job owns a run this long before another may look at it
POLL_AGAIN_SECONDS = 30
DISPATCH_LEASE_SECONDS = (
	120  # a sender that is silent this long is taken for dead: the run is looked for by its name
)
CREATED_SKEW_SECONDS = (
	120  # the clock of GitHub against ours: a run older than the dispatch minus this is not ours
)
FIND_TRIES = 3
FIND_PAUSE = 2
# the waits between the tries to delete a run: five tries, all inside 24 hours
DELETE_DELAYS = (60, 300, 1800, 7200, 21600)
DELETE_LIMIT_HOURS = 24
ACTIVE_RUN_STATES = ("dispatching", "searching", "queued", "in_progress")
LIVE_STATES = ("handed_over", "started")  # the states of an order whose run is followed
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
	if package.owner_problem(package.licence_owner(pack.licence)):
		return "licence_owner"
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
	if not (
		github.valid_repository(config["host_repository"]) and github.valid_workflow(config["host_workflow"])
	):
		raise github.GitHubError(0)  # a path that is not a repository and a file name is never put into a URL
	return github.Client(token(), config["host_repository"], config["host_workflow"])


def configured(config: dict | None = None) -> bool:
	"""Whether the automatic way can work at all: a token, a good key and a repository and a workflow that are names."""
	config = config or store.settings()
	return (
		bool(client_factory or token())
		and valid_public_key(config["order_public_key"])
		and github.valid_repository(config["host_repository"])
		and github.valid_workflow(config["host_workflow"])
	)


# --- the fields of the order --------------------------------------------------------------------------------------

FIELDS = [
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
	cart.OLD_RUN_ID,
]


def values(order: str, lock: bool = False) -> dict:
	"""The state and the run fields of the order; `lock` is a locking read (the transaction then holds the row, so a
	request of the owner that changes it waits until this one ends)."""
	rows = frappe.db.sql(
		"SELECT "
		+ ", ".join(f"`{name}`" for name in FIELDS)
		+ " FROM `tabSales Order` WHERE name = %s"
		+ (" FOR UPDATE" if lock else ""),
		(order,),
		as_dict=True,
	)
	return rows[0] if rows else frappe._dict()


def put(order: str, fields: dict, *, state_in=None, run_state_in=None) -> bool:
	"""Write run fields (code names only) with one UPDATE that holds only while the order is in the state that the
	caller saw: True when it was written."""
	assert set(fields) <= set(cart.CONTROL_FIELDS), fields
	where = ["name = %(order)s"]
	args = {**fields, "order": order}
	if state_in is not None:
		where.append("IFNULL(hosting_state, '') IN %(state_in)s")
		args["state_in"] = tuple(state_in)
	if run_state_in is not None:
		where.append("IFNULL(hosting_run_state, '') IN %(run_state_in)s")
		args["run_state_in"] = tuple(run_state_in)
	frappe.db.sql(
		"UPDATE `tabSales Order` SET "
		+ ", ".join(f"`{name}` = %({name})s" for name in fields)
		+ " WHERE "
		+ " AND ".join(where),
		args,
	)
	return state.changed() == 1


def after(seconds: int, at=None):
	"""`seconds` after `at`, or after now when the job has been running longer than `at` says."""
	base = max(at, state.now()) if at else state.now()
	return base + timedelta(seconds=seconds)


def utc_of(at):
	"""A moment of the clock of the site on the UTC clock (the run times are UTC: GitHub says so)."""
	offset = state.now() - state.utcnow()
	return at - timedelta(minutes=round(offset.total_seconds() / 60))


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
		started), UNKNOWN (maybe sent: never sent again, the job finds the run by its name; with `not_sent` it was not
		sent for certain)."""
		order = pack.order_ref
		row = values(order)
		if row[cart.RUN_STATE] == "dispatching":
			# a sender that died after the claim may have sent: never sent again, the run is looked for by its name
			if row[cart.RUN_AT] and utc_of(state.now()) - row[cart.RUN_AT] > timedelta(
				seconds=DISPATCH_LEASE_SECONDS
			):
				put(
					order,
					{cart.RUN_STATE: "searching", cart.POLL_AT: after(POLL_AGAIN_SECONDS)},
					run_state_in=("dispatching",),
				)
				frappe.db.commit()
				return transport.Result(transport.UNKNOWN, "dispatch_unknown")
			return transport.Result(transport.OK, "already_sent")  # another sender is at it
		if row[cart.RUN_ID] or row[cart.RUN_STATE]:
			return transport.Result(transport.OK, "already_sent")  # idempotent: one order, one dispatch
		if pack.extension and int(row[cart.DISPATCHES] or 0) > 0:
			return transport.Result(
				transport.UNKNOWN, "no_resend_update", not_sent=True
			)  # an old update must never be installed again
		if not self._claim(order):
			return transport.Result(transport.OK, "already_sent")
		config = store.settings()
		try:
			blob = encrypt(build_order(pack, admin_email_of(pack)), config["order_public_key"])
		except Exception:  # noqa: BLE001 - nothing was sent; the reason is a word, never the exception text
			self._release(order)
			return transport.Result(transport.UNKNOWN, "encrypt", not_sent=True)
		if len(blob) > MAX_BLOB:
			self._release(order)
			return transport.Result(transport.UNKNOWN, "blob_size", not_sent=True)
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
			found = self._find(pack, row)
			run_id, run_url = found if found else (None, None)
		self._store_run(order, run_id, run_url)
		return transport.Result(transport.OK, "dispatched")

	def _claim(self, order: str) -> bool:
		"""The second guard (the first is the claim of the hand-over): only the caller that changes the empty state sends.
		The time of the claim is the time the run is looked for from, and the lease after which a silent sender is dead."""
		frappe.db.sql(
			"UPDATE `tabSales Order` SET hosting_run_state = 'dispatching', hosting_run_at = %s, hosting_poll_at = %s,"
			" hosting_dispatches = IFNULL(hosting_dispatches, 0) + 1"
			" WHERE name = %s AND IFNULL(hosting_run_state, '') = '' AND IFNULL(hosting_run_id, '') = ''",
			(state.utcnow(), after(DISPATCH_LEASE_SECONDS), order),
		)
		moved = state.changed() == 1
		frappe.db.commit()  # visible to the other runner before the call goes out
		return moved

	def _release(self, order: str) -> None:
		put(order, {cart.RUN_STATE: None, cart.RUN_AT: None, cart.POLL_AT: None})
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
		put(
			order,
			{cart.RUN_STATE: "searching", cart.POLL_AT: after(POLL_AGAIN_SECONDS)},
			run_state_in=("dispatching", "searching"),
		)
		frappe.db.commit()
		return transport.Result(transport.UNKNOWN, code)

	def _find(self, pack, row):
		"""A few tries to find the run of a bare 204 by its name (GitHub makes it a moment later). Only a run made at or
		after this dispatch counts, and never the run of an earlier send."""
		name = run_name(pack.action, pack.domain, pack.order_ref)
		for attempt in range(FIND_TRIES):
			if attempt:
				sleep(FIND_PAUSE)
			try:
				found = self.client.find_run(
					name,
					since=utc_of(state.now()) - timedelta(seconds=DISPATCH_LEASE_SECONDS),
					exclude=_old_runs(row),
				)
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
			run_state_in=("dispatching", "searching"),
		)
		frappe.db.commit()

	def status(self, pack) -> transport.Result:
		row = values(pack.order_ref)
		return transport.Result(
			transport.OK, row[cart.RUN_STATE] or "", state=row[cart.RUN_STATE] or transport.UNKNOWN
		)


def _old_runs(row) -> tuple:
	"""The runs of earlier sends of this order (kept at GitHub): never taken for the run of this one."""
	return tuple(x for x in (row.get(cart.OLD_RUN_ID),) if x)


# --- the job that follows the runs ----------------------------------------------------------------------------------


def poll(at=None) -> dict:
	"""Every minute: look at the runs that are due, delete the runs of the orders that are done. A run is taken by one
	job only: the claim of a run gives it a lease of its own that starts when the run is taken."""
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
	try:
		client = make_client()
	except github.GitHubError:
		return result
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


def _age(row, at) -> timedelta | None:
	"""How long ago the dispatch was claimed (both on the UTC clock), None when it never was."""
	return utc_of(at) - row[cart.RUN_AT] if row[cart.RUN_AT] else None


def _follow(order: str, client, at) -> str:
	row = values(order)
	if row[cart.RUN_STATE] == "success":
		return _delete_if_still(order, row, client, at)
	age = _age(row, at)
	if row[cart.RUN_STATE] == "dispatching":
		return _check_sender(order, age, at)
	if row[cart.STATE] not in LIVE_STATES:
		put(
			order, {cart.POLL_AT: None}, state_in=(row[cart.STATE] or "",)
		)  # the owner moved it on: nothing to follow
		return "looked"
	late = age is not None and age > timedelta(minutes=RUN_TIMEOUT_MINUTES)
	found = None
	run_id = row[cart.RUN_ID]
	try:
		if not run_id:
			found = client.find_run(
				run_name(_action_of(order), row[cart.SUBDOMAIN] + ".fossdoc.com", order),
				since=(row[cart.RUN_AT] - timedelta(seconds=CREATED_SKEW_SECONDS))
				if row[cart.RUN_AT]
				else None,
				exclude=_old_runs(row),
			)
			if not found:
				return _wait_or_review(order, row, late, at=at)
			run_id = found[0]
		status, conclusion = client.get_run(run_id)
	except github.GitHubError as error:
		return _wait_or_review(order, row, late, f"http_{error.status}" if error.status else "no_answer", at)
	return _record(order, row, run_id, found, status, conclusion, late, at, client)


def _check_sender(order: str, age, at) -> str:
	"""A claim without a run: the sender is at work, or it died after the claim (it may have sent): then the run is
	looked for by its name and the order is never sent again."""
	if age is not None and age <= timedelta(seconds=DISPATCH_LEASE_SECONDS):
		put(order, {cart.POLL_AT: after(POLL_AGAIN_SECONDS, at)}, run_state_in=("dispatching",))
	else:
		put(order, {cart.RUN_STATE: "searching", cart.POLL_AT: after(0, at)}, run_state_in=("dispatching",))
	return "looked"


def _still(order: str, before):
	"""The order again, locked, when it is still the one that the poll looked at (same state class, same run); None when
	the owner or another job changed it meanwhile: then nothing is written."""
	row = values(order, lock=True)
	if row[cart.STATE] not in LIVE_STATES or (row[cart.RUN_ID] or None) != (before[cart.RUN_ID] or None):
		return None
	return row


def _record(order: str, before, run_id, found, status, conclusion, late, at, client) -> str:
	from fossdoc_shop.hosting import handover

	row = _still(order, before)
	if row is None:
		return "looked"
	if found:
		put(order, {cart.RUN_ID: found[0], cart.RUN_URL: found[1], cart.RUN_STATE: "queued"})
	attempt = int(row[cart.ATTEMPT] or 0)
	if status != "completed":
		put(order, {cart.RUN_STATE: "in_progress" if status == "in_progress" else "queued"})
		return _wait_or_review(order, values(order), late, at=at, locked=True)
	# the end of the run is written together with the state of the order, in one UPDATE: all or nothing
	if conclusion == "success":
		moved = handover.apply_result(
			order,
			handover.DONE,
			attempt,
			fields={cart.RUN_STATE: "success", cart.POLL_AT: at, cart.DELETE_ATTEMPTS: 0},
		)
		if moved:
			frappe.db.commit()  # `done` is booked before the run is deleted: a failed commit must not follow a delete
			_delete(order, values(order), client, at)
		return "ended"
	moved = handover.apply_result(
		order,
		handover.FAILED,
		attempt,
		reason="run_failed",
		fields={cart.RUN_STATE: "failure", cart.POLL_AT: None},
	)
	if moved:
		notify_review(order, "run_failed")
	return "ended"


def _action_of(order: str) -> str:
	"""The action of the order's run: update-licence for the order of a name that is already deployed."""
	subdomain = frappe.db.get_value("Sales Order", order, cart.SUBDOMAIN)
	first = frappe.db.get_value(store.DOCTYPE, subdomain, "first_order") if subdomain else None
	return package.UPDATE_LICENCE if first and first != order else package.DEPLOY


def _wait_or_review(order: str, row, late, note: str | None = None, at=None, locked: bool = False) -> str:
	"""The run has not ended: look again soon, or after 30 minutes hand the order to the owner (the run is kept)."""
	from fossdoc_shop.hosting import handover

	if not locked and _still(order, row) is None:
		return "looked"
	if not late:
		put(order, {cart.POLL_AT: after(POLL_AGAIN_SECONDS, at)}, state_in=LIVE_STATES)
		return "looked"
	moved = handover.apply_result(
		order,
		handover.UNKNOWN,
		int(row[cart.ATTEMPT] or 0),
		reason=note or "run_timeout",
		fields={cart.RUN_STATE: "needs_review", cart.POLL_AT: None},
	)
	if moved:
		notify_review(order, note or "run_timeout")
	return "ended"


def _delete_if_still(order: str, row, client, at) -> str:
	"""A finished order: one try to delete its run, when it is still the same finished run."""
	again = values(order, lock=True)
	if again[cart.RUN_STATE] != "success" or again[cart.RUN_ID] != row[cart.RUN_ID] or not row[cart.RUN_ID]:
		return "looked"
	return "deleted" if _delete(order, again, client, at) else "looked"


def _delete(order: str, row, client, at) -> bool:
	"""One try to delete the run of a finished order (five tries in 24 hours at most). True when it is gone."""
	tries = int(row[cart.DELETE_ATTEMPTS] or 0) + 1
	try:
		client.delete_run(row[cart.RUN_ID])
	except github.GitHubError:
		age = _age(row, at)
		over = tries >= len(DELETE_DELAYS) or (age is not None and age > timedelta(hours=DELETE_LIMIT_HOURS))
		if over:
			put(
				order,
				{cart.RUN_STATE: "delete_failed", cart.POLL_AT: None, cart.DELETE_ATTEMPTS: tries},
				run_state_in=("success",),
			)
		else:
			put(
				order,
				{cart.DELETE_ATTEMPTS: tries, cart.POLL_AT: after(DELETE_DELAYS[tries - 1], at)},
				run_state_in=("success",),
			)
		return False
	put(
		order,
		{cart.RUN_STATE: "deleted", cart.POLL_AT: None, cart.DELETE_ATTEMPTS: tries},
		run_state_in=("success",),
	)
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
