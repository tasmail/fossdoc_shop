"""The package of a hand-over (plan 4.3): the two files and the values that the host's `deploy-tenant` takes.

`build_package` is pure Python (no Frappe) and is tested on the names, the sizes and the JSON. `build` reads the order.
Nothing here prints a file or an address: a `Package` has no readable repr of its contents, errors carry a code and
never a value, and `inputs()` holds only names (the plan 4.3 rule: never the content of a file, never the e-mail, in
a workflow input or a log).
"""

import hashlib
import json
import re
from dataclasses import dataclass, field

from fossdoc_shop.hosting import validate

DEPLOY = "deploy"  # a new name: the init file and the licence
UPDATE_LICENCE = "update-licence"  # an order of a name that is already deployed: the licence only
INBOX = "/srv/fossdoc/inbox"
STAGING = (
	"fd-incoming"  # a directory of the owner on the host (mode 0700) where the files wait until they are 600
)
FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")  # TH:315
HOST_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,99}")
MAX_LICENCE = 64 * 1024
MAX_INIT = 4 * 1024
HASH_LENGTH = 12

# the instruction for the owner: scp creates files of mode 644 and the host wants 600 in a directory of mode 0700
FILE_MODE_NOTE = (
	"Copy the files into the inbox of the host. A copy with scp creates files of mode 644 and the init file holds an "
	f"e-mail address, so the commands below copy into a directory of mode 0700 first, make both files mode 600 "
	f"(chmod 600) there, and only then move them into the inbox {INBOX}, which must stay at mode 0700."
)


class PackageError(Exception):
	"""The package cannot be made. `code` is a word (never a value): licence, subdomain, org_name, admin_email, size,
	name_state, order."""

	def __init__(self, code: str):
		super().__init__(code)
		self.code = code


@dataclass(frozen=True)
class Package:
	order_ref: str
	subdomain: str
	action: str
	host: str
	licence_name: str
	licence: bytes = field(repr=False)
	init_name: str | None = None
	init: bytes | None = field(default=None, repr=False)

	@property
	def domain(self) -> str:
		return validate.derived_domain(self.subdomain)

	def inputs(self) -> dict:
		"""The values of the workflow: names and words only."""
		values = {
			"action": self.action,
			"host": self.host,
			"subdomain": self.subdomain,
			"licence_file": self.licence_name,
			"confirm": self.domain,
			"confirm_domain": self.domain,
			"order_ref": self.order_ref,
		}
		if self.init_name:
			values["init_file"] = self.init_name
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

	def commands(self) -> list[str]:
		"""The lines for the owner's shell; the names were checked against FILE_NAME, so they need no quoting."""
		host = self.host if HOST_NAME.fullmatch(self.host or "") else "<host>"
		names = " ".join(self.files())
		# scp makes files of mode 644 and the init file holds an e-mail: they are copied into a directory of mode 0700 of
		# the owner's own, made 600 there and only then moved into the inbox
		return [
			f"ssh {host} 'mkdir -p -m 0700 {STAGING}'",
			f"scp {names} {host}:{STAGING}/",
			f"ssh {host} 'cd {STAGING} && chmod 600 {names} && mv {names} {INBOX}/ && cd .. && rmdir {STAGING} && chmod 0700 {INBOX}'",
			"gh workflow run deploy-tenant.yml "
			+ " ".join(f"-f {key}={value}" for key, value in self.inputs().items()),
		]


def licence_file_name(subdomain: str, licence: bytes) -> str:
	return f"l-{subdomain}-{hashlib.sha256(licence).hexdigest()[:HASH_LENGTH]}.xml"


def init_file_bytes(org_name: str, admin_email: str) -> bytes:
	"""`{"org_name": ..., "admin_email": ...}`: UTF-8 without a byte order mark, exactly these two keys."""
	return json.dumps({"org_name": org_name, "admin_email": admin_email}, ensure_ascii=False).encode("utf-8")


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
	"""The package of an order. The values are checked again here (a manual order never went through the cart)."""
	if validate.subdomain_rule(subdomain) is not None:
		raise PackageError("subdomain")
	if not licence:
		raise PackageError("licence")
	if len(licence) > MAX_LICENCE:
		raise PackageError("size")
	licence_name = licence_file_name(subdomain, licence)
	init_name = init = None
	action = UPDATE_LICENCE
	if new_name:
		org_name = validate.normalise_org_name(org_name or "")
		if validate.org_name_problem(org_name):
			raise PackageError("org_name")
		if not validate.admin_email_valid(admin_email or ""):
			raise PackageError("admin_email")
		init = init_file_bytes(org_name, admin_email)
		if len(init) > MAX_INIT:
			raise PackageError("size")
		init_name = f"{validate.derived_domain(subdomain)}.json"
		action = DEPLOY
	for name in (licence_name, init_name):
		if name is not None and not FILE_NAME.fullmatch(name):
			raise PackageError("subdomain")
	return Package(
		order_ref=order_ref,
		subdomain=subdomain,
		action=action,
		host=host or "",
		licence_name=licence_name,
		licence=licence,
		init_name=init_name,
		init=init,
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
