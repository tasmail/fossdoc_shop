"""The package of a hand-over (plan 4.3), the MANUAL way: the files and the values that the host's `deploy-tenant`
takes when the owner puts the files into the inbox of the host by hand (the fallback while the automatic transport is off).

The contract is `docs/tenant-shop-handover.md` of the hosting repository. The shop supplies the `domain`, the licence
(`licence_file`: the NAME of a file in the inbox) and, for a new tenant, the init file `<domain>.json` with the e-mail
of the buyer. The shop has no input, no field and no duty about the version of the server: the hosting decides it. A
new licence of a server that exists is the action `update-licence` with the new licence file and no init file.
`confirm_domain` must stay empty for both and is never built here.

`build_package` is pure Python (no Frappe) and is tested on the names, the sizes and the JSON. `build` reads the order.
Nothing here prints a file or an address: a `Package` has no readable repr of its contents, errors carry a code and
never a value, and `inputs()` holds only names and words (never the content of a file, never the e-mail).
"""

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from xml.etree import ElementTree

from fossdoc_shop.hosting import validate

DEPLOY = "deploy"  # a new name: the init file and the licence
UPDATE_LICENCE = "update-licence"  # a new licence of a server that exists (the top-up): the licence only
# `remove` is the owner's own act and is never built here
INBOX = "/srv/fossdoc/inbox"  # on the host, owned by runner:runner, mode 0700
STAGING = "fd-incoming"  # a directory of the owner (mode 0700) on the host where the files wait: they hold an e-mail
REPOSITORY = "tasmail/fossdoc-infra"
WORKFLOW = "deploy-tenant.yml"
FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")  # the rule of the host for a file in the inbox
HOST_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,99}")
ORDER_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")  # the rule of the host for `order_ref`
MAX_LICENCE = 64 * 1024
MAX_INIT = 4 * 1024
HASH_LENGTH = 12
OWNER_MIN = (
	2  # LicenseOwner names the main department of the server: 2 to 100 characters, no control character
)
OWNER_MAX = 100

FILE_MODE_NOTE = (
	f"Put both files into the inbox {INBOX} of the host as the host's own example does: owner runner, group runner, "
	"mode 600 (sudo install -o runner -g runner -m 600). The inbox itself belongs to runner and has mode 0700, so only "
	"root and runner can write there: copy the files to a directory of yours that has mode 0700 first (the init "
	"file holds an e-mail address), then install them from there and remove your copies. The commands below do it. Over a non-interactive ssh `sudo install` needs sudo without a prompt for that user (NOPASSWD) (otherwise sudo says that a terminal is required): run the install line in an interactive ssh session in that case."
)

# the owner's marks against the host's `RESULT ok|refused|failed action= domain= phase= exit=` (the last line of the
# log of the run; in the API `refused` and `failed` are both `failure`, only the line tells them apart)
RESULT_GUIDE = (
	(
		"started",
		(
			"The run is queued or running (status queued or in_progress). The run name is "
			"'deploy-tenant PRODUCTION <action> <domain> <order_ref>': find it by the domain."
		),
	),
	(
		"done",
		(
			"Mark done only when the run is green and its RESULT line says RESULT ok. For a NEW server (action "
			"deploy) also wait for welcome=sent in the job summary (or at the end of the RESULT line): the HOST mails "
			"the buyer, the shop sends nothing; with welcome=failed the tenant works but the buyer was not told: start "
			"the deploy of the same domain again, it sends the mail again, and mark done after welcome=sent. For a "
			"new licence (action update-licence) the host sends the buyer nothing: mark done at RESULT ok, the shop "
			"then tells the customer that the licence is updated."
		),
	),
	(
		"refused",
		(
			"The RESULT line says refused (phase preflight or dump, or phase=- for a refusal before the phases): "
			"nothing was changed. Mark refused only when the reason is the NAME itself (a reserved name, a DNS "
			"record that points elsewhere, a name that belongs to another tenant): the customer is then asked to "
			"choose another address. When the reason is one of our inputs (a licence or init "
			"file that is missing or rejected, a licence that another tenant uses), fix it and start the same run "
			"again: do not mark anything. A payment (update-licence) that LATER payments of the same server were planned on "
			"cannot be given up by a refusal of the host: it is held as failed (note host_refused), the later ones wait "
			"for it (waits_for_earlier). Fix the cause and press 'Hand over again' on the EARLIER one; or refuse from the "
			"end of the chain (the last payment first, a payment that waits can be refused too)."
		),
	),
	(
		"failed",
		(
			"The RESULT line says failed (a phase ran and failed): the tenant is kept as it is and a new deploy of "
			"the same domain resumes it with the same licence file. Mark failed, then 'Hand over again' or start "
			"the run again by hand."
		),
	),
	(
		"no RESULT line",
		(
			"A run that failed in the guard (a bad input shape, not main) has no RESULT line at all and changed "
			"nothing: fix the input and start again, mark nothing. The log also holds comment lines that mention "
			"RESULT; only a line of the form 'RESULT ok|refused|failed action=<action> domain=<domain> phase=<p> "
			"exit=<n>' with your domain counts, and the last such line is the result. The line 'summary mail: ... "
			"RESULT sent' is the mail step and is not the result."
		),
	),
)
FOLLOW_COMMANDS = (
	f"gh run list -R {REPOSITORY} --workflow {WORKFLOW} --limit 5 --json databaseId,status,conclusion,displayTitle",
	f"gh run watch <databaseId> -R {REPOSITORY} --exit-status",
	f"gh run view <databaseId> -R {REPOSITORY} --log | grep -E 'RESULT (ok|refused|failed) action=' | tail -n 1",
)


class PackageError(Exception):
	"""The package cannot be made. `code` is a word (never a value): licence, licence_owner, subdomain, org_name,
	admin_email, size, name_state, order."""

	def __init__(self, code: str):
		super().__init__(code)
		self.code = code


def licence_owner(licence: bytes) -> str | None:
	"""The `LicenseOwner` of a licence file, the name that the host gives to the main department; None when the file
	is not an XML licence or has none."""
	try:
		root = ElementTree.fromstring(licence.removeprefix(b"\xef\xbb\xbf"))
	except ElementTree.ParseError:
		return None
	for element in root.iter():
		if element.tag.rsplit("}", 1)[-1] == "LicenseOwner":
			return element.text
	return None


def owner_problem(owner: str | None) -> bool:
	"""True when the host would fail the run in the step of the department (empty, shorter than 2, longer than 100,
	a control character)."""
	if not owner or not OWNER_MIN <= len(owner) <= OWNER_MAX:
		return True
	return any(unicodedata.category(c).startswith("C") for c in owner)


@dataclass(frozen=True)
class Package:
	order_ref: str  # the id of the order: an optional input of the host (the run name, the audit line)
	subdomain: str
	action: str
	host: str  # the host that the owner copies the files to (ssh); not an input of the workflow
	licence_name: str
	licence: bytes = field(repr=False)
	init_name: str | None = None
	init: bytes | None = field(default=None, repr=False)
	extension: bool = False  # the order of a name that is already deployed: a new licence for the same server

	@property
	def domain(self) -> str:
		return validate.derived_domain(self.subdomain)

	@property
	def department(self) -> str | None:
		"""The name that the host gives to the main department: the LicenseOwner of the licence file."""
		return licence_owner(self.licence)

	def inputs(self) -> dict:
		"""The inputs of `deploy-tenant`: names and words only. `confirm_domain` is left out on purpose (it must be empty
		for these actions), so is `debug`. `order_ref` is the id of the order, in the run name; it is left out when it
		does not fit the rule of the host."""
		values = {
			"action": self.action,
			"domain": self.domain,
			"licence_file": self.licence_name,
		}
		if ORDER_REF.fullmatch(self.order_ref or ""):
			values["order_ref"] = self.order_ref
		return values

	def sizes(self) -> dict:
		return {
			self.licence_name: len(self.licence),
			**({self.init_name: len(self.init)} if self.init_name and self.init is not None else {}),
		}

	def files(self) -> dict:
		"""name -> bytes, for the transport (and the download of the owner)."""
		return {
			self.licence_name: self.licence,
			**({self.init_name: self.init} if self.init_name and self.init is not None else {}),
		}

	def workflow_command(self) -> str:
		"""The line that starts the run."""
		return f"gh workflow run {WORKFLOW} -R {REPOSITORY} --ref main " + " ".join(
			f"-f {key}={value}" for key, value in self.inputs().items()
		)

	def commands(self) -> list[str]:
		"""The lines for the owner's shell; the names were checked against FILE_NAME, so they need no quoting.

		The files go through a directory of the owner with mode 0700 (the init file holds an e-mail address and scp makes
		files of mode 644), then `sudo install` puts them into the inbox as the host's own example does."""
		host = self.host if HOST_NAME.fullmatch(self.host or "") else "<host>"
		names = list(self.files())
		install = " && ".join(
			f"sudo install -o runner -g runner -m 600 {name} {INBOX}/{name}" for name in names
		)
		lines = [
			f"ssh {host} 'mkdir -p -m 0700 {STAGING} && chmod 0700 {STAGING}'",
			f"scp {' '.join(names)} {host}:{STAGING}/",
			f"ssh {host} 'cd {STAGING} && {install} && rm -f {' '.join(names)}'",
		]
		lines.append(self.workflow_command())
		return lines


def licence_file_name(subdomain: str, licence: bytes) -> str:
	return f"l-{subdomain}-{hashlib.sha256(licence).hexdigest()[:HASH_LENGTH]}.xml"


def init_file_bytes(admin_email: str) -> bytes:
	"""`{"admin_email": ...}`: UTF-8 without a byte order mark. The host ignores `org_name` (with a warning) and names
	the department after the `LicenseOwner` of the licence, so the file has the one key that the host needs."""
	return json.dumps({"admin_email": admin_email}, ensure_ascii=False).encode("utf-8")


def build_package(
	*,
	order_ref: str,
	subdomain: str,
	org_name: str,
	admin_email: str,
	licence: bytes,
	host: str = "",
	new_name: bool = True,
) -> Package:
	"""The package of an order. The values are checked again here (a manual order never went through the cart).

	`org_name` is not written to any file: it is checked because it is the `LicenseOwner` of the licence, which the
	host turns into the name of the main department."""
	if validate.subdomain_rule(subdomain) is not None:
		raise PackageError("subdomain")
	if not licence:
		raise PackageError("licence")
	if len(licence) > MAX_LICENCE:
		raise PackageError("size")
	licence_name = licence_file_name(subdomain, licence)
	# the licence of a new server and a new licence of a server alike must have an owner that the host takes for a name
	# intentionally stricter than the host (code points instead of UTF-16 units, every C* category refused)
	if owner_problem(licence_owner(licence)):
		raise PackageError("licence_owner")  # the host would fail in the department step
	init_name = init = None
	if new_name:
		org_name = validate.normalise_org_name(org_name or "")
		if validate.org_name_problem(org_name):
			raise PackageError("org_name")
		if not validate.admin_email_valid(admin_email or ""):
			raise PackageError("admin_email")
		init = init_file_bytes(admin_email)
		if len(init) > MAX_INIT:
			raise PackageError("size")
		init_name = f"{validate.derived_domain(subdomain)}.json"
	for name in (licence_name, init_name):
		if name is not None and not FILE_NAME.fullmatch(name):
			raise PackageError("subdomain")
	return Package(
		order_ref=order_ref,
		subdomain=subdomain,
		action=DEPLOY if new_name else UPDATE_LICENCE,
		host=host or "",
		licence_name=licence_name,
		licence=licence,
		init_name=init_name,
		init=init,
		extension=not new_name,
	)


def build(order: str, host: str = "", issue: bool = True) -> Package:
	"""The package of the Sales Order from its stored values, the frozen administrator e-mail and the licence file
	that the payment attached (with `issue` the file is made now when the payment could not make it, from the stored
	payment time; a read-only caller, such as a page that is fetched with GET, passes `issue=False`)."""
	import frappe

	from fossdoc_shop import licensing
	from fossdoc_shop.hosting import cart, store

	row = frappe.db.get_value(
		"Sales Order",
		order,
		[cart.SUBDOMAIN, cart.ORG_NAME, cart.ADMIN_EMAIL, cart.PAID_AT],
		as_dict=True,
	)
	if not row or not row[cart.SUBDOMAIN]:
		raise PackageError("order")
	subdomain = row[cart.SUBDOMAIN]
	domain = frappe.db.get_value(store.DOCTYPE, subdomain, ["status", "first_order"], as_dict=True)
	# the name must be ours and used by this order (ordered, or already a tombstone); never reserved, never blocked
	if not domain or domain.status not in ("ordered", "tombstone"):
		raise PackageError("name_state")
	new_name = domain.first_order == order
	file = licensing.issued_file(order)
	if not file and issue:
		file = licensing.issue_for_order(order, paid_at=row[cart.PAID_AT])
	if not file:
		raise PackageError("licence")
	content = frappe.get_doc("File", file).get_content()
	content = content.encode("utf-8") if isinstance(content, str) else content
	return build_package(
		order_ref=order,
		subdomain=subdomain,
		org_name=row[cart.ORG_NAME],
		admin_email=row[cart.ADMIN_EMAIL],
		licence=content,
		host=host,
		new_name=new_name,
	)
