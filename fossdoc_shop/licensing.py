"""The licence of the FossDoc server for a paid order.

The server reads an XML document that the old generator of the product (Foss.FossDoc.Licensing) wrote and signed
with XML-DSig (RSA, SHA-1, an enveloped signature, no key info): the type, the number of users, an `Info` element
with a flag for every licensed module, the owner, the localization, the version of the server and the number of
users of the digital signature. This module writes the same document for the lines of an order and signs it with
the private key of the version, which lives in the Password field of FossDoc Shop Settings (never in the code).

An order gets a licence only when every line is known (see MODULE_TAGS) and the key is set; anything else is left
to a manager, and the letter to the customer says that he will be contacted. The one exception is the rental of a
hosted server (an order with a server address while the hosting is switched on): it gets the `rental` profile, the
licence of a server that the shop itself prepares, valid for the term of the setting (see rental_spec).
"""

import base64
import hashlib
import html
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

import frappe
from dateutil.relativedelta import relativedelta
from frappe import _
from lxml import etree

LICENSE_NS = "http://www.foss.kharkov.ua/FossDoc/ApplicationServer/License"
DSIG_NS = "http://www.w3.org/2000/09/xmldsig#"
LICENSE_FILE = "License.xml"
SETTINGS = "FossDoc Shop Settings"
ROOT_TAG = "FossDocApplicationServerLicense"
LICENSE_TYPE = "FossDoc"
LOCALIZATION = "uk-UA"

# The licence of the demo: the type and the date format of the old generator, every module of the product on.
DEMO_TYPE = "Generic"
EXPIRE_FORMAT = "%m/%d/%Y %H:%M:%S"
DEMO_TAGS = [
	"History",
	"EventLogger",
	"DirectoryIntegration",
	"InternetMailTransport",
	"WebXsp",
	"NotificationsRouting",
	"DocumentDiscussion",
	"CalculatedFields",
	"OCRTesseract",
	"EDI",
	"Vchasno",
	"ControllableDocument",
	"DocumentTransferJournal",
	"WorkStatistics",
	"EDMS_CitizenRequests",
	"EDMS_Projects",
	"EDMS_Reminders",
	"EDMS_InternalNotes",
	"EDMS_Resolutions",
	"SEV",
	"SEV_NPA",
	"EDMS_Assistants",
	"EDMS_BarcodingDocuments",
	"EDMS_Workflows_StoreActingUsersInWorkflowPoints",
	"EDMS_Workflows_ShortCode_ExecutorIsWorkflowAuthor",
	"EDMS_ApprovalWithDepartmentsHeads",
	"EDMS_Workflows_RestrictFreeRoutingByGroups",
	"EDMS_Workflows_ExecutionStatus",
	"EDMS_DigitalSignature",
	"EDMS_DigitalSignature_DocumentStatus",
]

# The licence of a rental of a hosted server: the key set of the demo, every module of the shop and the keys of the
# sold modules that the shop had no element for. The keys are the ones the generator of the product writes
# (Foss.FossDoc.Licensing.Generator.GUI, Controls/*); a test pins them. A rental does not get the keys that the
# generator also knows but the shop does not sell as a module of the calculator (see RENTAL_MODULE_TAGS).
RENTAL_EXTRA_TAGS = [
	"MobileID",
	"DocumentArchive",
	"WebPortalIntegration",
	"WebPortalApproval",
	"OnlineEditor",
]
PROFILES = ("purchase", "demo", "rental")

SEAT = "FD-SEAT"
ECP_SEAT = "FD-ECP-SEAT"
RENT_SEAT = "FD-RENT-SEAT"

# The module of the shop (FD-MOD-<id>) -> the elements of `Info` that switch it on. An empty list is a module that
# the platform has always; None is a module whose element is not known yet: an order with it is left to a manager.
MODULE_TAGS: dict[str, list[str] | None] = {
	"fosslook-platform": [],
	"storage": [],
	"resolution": ["EDMS_Resolutions"],
	"document-projects": ["EDMS_Projects"],
	"recurring-tasks": ["EDMS_Reminders"],
	"service-desk": ["EDMS_InternalNotes"],
	"transfer-journal": ["DocumentTransferJournal"],
	"history": ["History"],
	"web-server": ["WebXsp"],
	"domain-authorisation": ["DirectoryIntegration"],
	"control": ["ControllableDocument"],
	"citizen-request": ["EDMS_CitizenRequests"],
	"audit": ["EventLogger"],
	"statistics": ["WorkStatistics"],
	"internet-mail": ["InternetMailTransport"],
	"calcfields": ["CalculatedFields"],
	"routing_notifier": ["NotificationsRouting"],
	"document-chat": ["DocumentDiscussion"],
	"mobileid": ["MobileID"],
	"ptah": ["EDI"],
	"vchasno": ["Vchasno"],
	"assistant": None,
	"web_portal": None,
	"sev": None,
	"scanning": None,
	"archive": None,
	"qrcode": None,
	"execution_status": None,
}
# The module ids of the old calculator (ModulesInformer.xml) -> the elements of `Info` that a rental has for them.
# The ones that MODULE_TAGS leaves unknown (a purchase of them is still left to a manager) are matched with the
# keys of the generator of the product by its own names: the module "assistants" is EDMS_Assistants, the archive
# server DocumentArchive, the execution state EDMS_Workflows_ExecutionStatus, the QR codes
# EDMS_BarcodingDocuments (the key of the QR code schema of the server), the integration with SEV SEV and SEV_NPA
# (the second is the "NPA projects" add-on of the first), the web portal WebPortalIntegration and
# WebPortalApproval (the generator has the two; which of them the module "web portal" means is not knowable
# from the code, so a rental has both), the recognition OCRTesseract (the engine of the server that is used when
# this key is set; the key OCR alone, the other engine, is not given).
RENTAL_ONLY_TAGS: dict[str, list[str]] = {
	"assistant": ["EDMS_Assistants"],
	"web_portal": ["WebPortalIntegration", "WebPortalApproval"],
	"sev": ["SEV", "SEV_NPA"],
	"scanning": ["OCRTesseract"],
	"archive": ["DocumentArchive"],
	"qrcode": ["EDMS_BarcodingDocuments"],
	"execution_status": ["EDMS_Workflows_ExecutionStatus"],
}
# Lines that change nothing in the licence: databases, services, the providers of the digital signature.
NEUTRAL_PREFIXES = ("FD-DB-", "FD-SRV-")
DIGITAL_SIGNATURE_TAG = "EDMS_DigitalSignature"

RENTAL_MODULE_TAGS: dict[str, list[str]] = {
	module: (tags if tags is not None else RENTAL_ONLY_TAGS[module]) for module, tags in MODULE_TAGS.items()
}


def _rental_tags() -> list[str]:
	tags = list(DEMO_TAGS)
	for extra in [*[tag for known in RENTAL_MODULE_TAGS.values() for tag in known], *RENTAL_EXTRA_TAGS]:
		if extra not in tags:
			tags.append(extra)
	return tags


RENTAL_TAGS = _rental_tags()


@dataclass
class Spec:
	"""What the licence says."""

	owner: str
	users: int
	version: str
	ecp_users: int = 0
	tags: list[str] = field(default_factory=list)
	# a demo licence has an end that cannot be prolonged; a rental one has an end that can
	expires: datetime | None = None
	profile: str | None = None  # purchase | demo | rental; None is read from `expires` as the code always did
	plan: object = field(
		default=None, compare=False, repr=False
	)  # of a rental: the plan the licence was made from

	def __post_init__(self):
		if self.profile is None:
			self.profile = "demo" if self.expires is not None else "purchase"
		if self.profile not in PROFILES:
			raise ValueError(f"unknown licence profile: {self.profile}")
		if self.profile != "purchase" and self.expires is None:
			raise ValueError(f"the {self.profile} licence has an end")
		if self.profile == "purchase" and self.expires is not None:
			# a purchase has no end: the date would be dropped without a word, so it is refused
			raise ValueError("the purchase licence has no end")

	def lines(self) -> list[str]:
		"""The parameters in words, for the letter and the order."""
		out = [_("Користувачів: {0}").format(self.users)]
		if self.ecp_users:
			out.append(_("Користувачів з ЕЦП: {0}").format(self.ecp_users))
		# the version of the server is a technical detail: it is in the licence file, not in the words for the customer; the
		# end of a rental licence (with its buffer) is never said either: the customer is told "paid until" (hosting/status.py)
		# a rental has every module: its list would be the whole key set
		if self.tags and self.profile != "rental":
			out.append(_("Модулі: {0}").format(", ".join(self.tags)))
		return out


@dataclass
class Rental:
	"""The terms of the rental licence of a hosted server: the number of months and the moment of the payment."""

	months: int
	paid_at: datetime | None = None  # UTC, naive; the clock at the moment of the call when not given
	paid_until: datetime | None = None  # the end of the paid period; without it: the payment + months
	buffer: int = 0  # whole months that the licence ends after the paid period
	expires: datetime | None = (
		None  # the end of the licence when it is already known (hosting/plan.py: the anchor day)
	)
	users: int | None = None  # the seats of the licence when they are not the rental line (added seats)
	plan: object = field(default=None, compare=False, repr=False)  # hosting/plan.py: what the order pays for


def rental_spec(owner: str, users: int, version: str, rental: Rental) -> Spec:
	"""The `rental` licence: N users, every module, no users of the digital signature, an end in UTC that is the end of the
	paid period (the payment plus the months; the day is kept or, in a shorter month, its last day) plus the buffer."""
	paid_at = rental.paid_at or datetime.now(timezone.utc).replace(tzinfo=None)
	return Spec(
		owner=owner,
		users=users,
		version=version,
		tags=list(RENTAL_TAGS),
		expires=rental.expires
		or (rental.paid_until or paid_at.replace(microsecond=0) + relativedelta(months=int(rental.months)))
		+ relativedelta(months=int(rental.buffer)),
		profile="rental",
		plan=rental.plan,
	)


def spec_from_lines(lines: list[dict], owner: str, version: str, rental: Rental | None = None) -> Spec | None:
	"""The licence of the lines of an order [{item_code, qty}], or None when it cannot be made automatically.

	The rental item gets a licence only when `rental` says that the order is a hosted rental (the caller decides it);
	then the order may hold nothing else that is licensed. Without `rental` a rental is left to a manager, as before."""
	if any(line["item_code"] == RENT_SEAT for line in lines):
		return _rental_from_lines(lines, owner, version, rental) if rental else None
	users = ecp_users = 0
	tags: list[str] = []
	for line in lines:
		code, qty = line["item_code"], int(line.get("qty") or 0)
		if code == SEAT:
			users += qty
		elif code == ECP_SEAT:
			ecp_users += qty
		elif code.startswith("FD-MOD-"):
			known = MODULE_TAGS.get(code.removeprefix("FD-MOD-"), None)
			if known is None:
				return None
			tags += [tag for tag in known if tag not in tags]
		elif code.startswith("FD-ECP-"):
			if DIGITAL_SIGNATURE_TAG not in tags:
				tags.append(DIGITAL_SIGNATURE_TAG)
		elif not code.startswith(NEUTRAL_PREFIXES):
			return None
	if users <= 0:
		return None
	if ecp_users and DIGITAL_SIGNATURE_TAG not in tags:
		tags.append(DIGITAL_SIGNATURE_TAG)
	return Spec(owner=owner, users=users, version=version, ecp_users=ecp_users, tags=tags)


def foreign_rental_codes(codes) -> list[str]:
	"""The item codes of an order of a rented server that the licence cannot take: the order may hold the rental item and
	the neutral lines (databases, services) and nothing else. Empty when the order can get its licence."""
	return [c for c in codes if c != RENT_SEAT and not c.startswith(NEUTRAL_PREFIXES)]


def _rental_from_lines(lines: list[dict], owner: str, version: str, rental: Rental) -> Spec | None:
	"""A rental order is the rental item and the neutral lines (databases, services); anything else goes to a manager:
	a seat (FD-SEAT), a module (FD-MOD-*), the digital signature (FD-ECP-*: a rental licence has no users of it) and
	any unknown item. The test is the one below: a line is either the rental item or a neutral one."""
	users = 0
	for line in lines:
		code = line["item_code"]
		if code == RENT_SEAT:
			users += int(line.get("qty") or 0)
		elif not code.startswith(NEUTRAL_PREFIXES):
			return None  # includes every FD-ECP-* line: they are not neutral
	if rental.users:
		users = rental.users  # added seats: the licence has the seats of the server plus them
	if users <= 0:
		return None
	return rental_spec(owner, users, version, rental)


# The XML ---------------------------------------------------------------------------------------------------


def _element(parent, name: str, text: str):
	child = etree.SubElement(parent, f"{{{LICENSE_NS}}}{name}")
	child.text = text
	return child


def build_document(spec: Spec, license_id: str):
	"""The unsigned licence, in the order of elements that the generator of the product writes."""
	root = etree.Element(f"{{{LICENSE_NS}}}{ROOT_TAG}", nsmap={None: LICENSE_NS})
	demo = spec.profile == "demo"
	_element(root, "ID", license_id)
	_element(root, "Type", DEMO_TYPE if demo else LICENSE_TYPE)
	_element(root, "MaxUserAccounts", str(spec.users))
	_element(root, "SchemaExtendingAllowed", "true")
	info = etree.SubElement(root, f"{{{LICENSE_NS}}}Info")
	if demo:
		_element(info, "LicenseOwner", spec.owner)
		_element(info, "ExpireDate", spec.expires.strftime(EXPIRE_FORMAT))
		_element(info, "ExpireDateNotProlongable", "true")
	else:
		_element(info, "Commercial", "true")
		_element(info, "LicenseOwner", spec.owner)
		if spec.profile == "rental":  # the place of the generator: after the owner, before the localization
			_element(info, "ExpireDate", spec.expires.strftime(EXPIRE_FORMAT))
		_element(info, "Localization", LOCALIZATION)
	if spec.ecp_users:
		_element(info, "DigitalSignatureUsersCount", str(spec.ecp_users))
	_element(info, "Version", spec.version)
	for tag in spec.tags:
		_element(info, tag, "true")
	return root


def _b64(value: bytes) -> str:
	return base64.b64encode(value).decode()


def _numbers(xml) -> dict[str, int]:
	"""The parts of the key by the lower-cased name of the element: Frappe lower-cases the names that look like
	HTML tags (<P> and <Q> become <p> and <q>) when it saves a value, so the case is not trusted."""
	return {
		element.tag.lower(): int.from_bytes(base64.b64decode(element.text or ""), "big")
		for element in xml
		if isinstance(element.tag, str)
	}


def load_private_key(key_xml: str):
	"""The key in the format of .NET (<RSAKeyValue>) as a key of the `cryptography` library."""
	from cryptography.hazmat.primitives.asymmetric import rsa

	xml = etree.fromstring(html.unescape(key_xml).strip().encode())
	part = _numbers(xml)
	missing = [
		name for name in ("modulus", "exponent", "p", "q", "d", "dp", "dq", "inverseq") if name not in part
	]
	if missing:
		raise ValueError(f"the key lacks: {', '.join(missing)}")
	public = rsa.RSAPublicNumbers(part["exponent"], part["modulus"])
	return rsa.RSAPrivateNumbers(
		p=part["p"],
		q=part["q"],
		d=part["d"],
		dmp1=part["dp"],
		dmq1=part["dq"],
		iqmp=part["inverseq"],
		public_numbers=public,
	).private_key()


def _dsig(parent, name: str, **attributes):
	return etree.SubElement(parent, f"{{{DSIG_NS}}}{name}", attributes)


def sign(root, private_key) -> None:
	"""Append the enveloped signature of the way of .NET SignedXml: the digest of the canonical document, then
	the signature of the canonical SignedInfo (inclusive C14N, RSA-SHA1)."""
	from cryptography.hazmat.primitives import hashes
	from cryptography.hazmat.primitives.asymmetric import padding

	digest = hashlib.sha1(etree.tostring(root, method="c14n")).digest()
	signature = etree.SubElement(root, f"{{{DSIG_NS}}}Signature", nsmap={None: DSIG_NS})
	signed_info = _dsig(signature, "SignedInfo")
	_dsig(signed_info, "CanonicalizationMethod", Algorithm="http://www.w3.org/TR/2001/REC-xml-c14n-20010315")
	_dsig(signed_info, "SignatureMethod", Algorithm=f"{DSIG_NS}rsa-sha1")
	reference = _dsig(signed_info, "Reference", URI="")
	transforms = _dsig(reference, "Transforms")
	_dsig(transforms, "Transform", Algorithm=f"{DSIG_NS}enveloped-signature")
	_dsig(reference, "DigestMethod", Algorithm=f"{DSIG_NS}sha1")
	_dsig(reference, "DigestValue").text = _b64(digest)
	# Not the inclusive form of lxml: libxml2 writes a stray xmlns="" on the children of an element with an empty
	# attribute (<Reference URI="">) when it canonicalizes a part of a document, and the server (.NET SignedXml) does
	# not, so a signature over that form is refused as a violation of the integrity of the licence. The exclusive form
	# is the one that the signature of a licence of the generator of the product verifies against (a test checks it).
	canonical = etree.tostring(signed_info, method="c14n", exclusive=True)
	value = private_key.sign(canonical, padding.PKCS1v15(), hashes.SHA1())
	_dsig(signature, "SignatureValue").text = _b64(value)


def ensure_localization(root, spec: Spec) -> bool:
	"""A licence of a server (not the demo) must say `<Localization>uk-UA</Localization>` inside `Info` BEFORE it is
	signed: the hosting applies the language of a tenant once, at the first start of its database, from this element,
	and a later licence cannot change it. Adds the element (after the owner and the end date, where the generator puts
	it) when it is missing or empty. Returns True when it had to add it."""
	if spec.profile == "demo":
		return False
	info = root.find(f"{{{LICENSE_NS}}}Info")
	found = info.find(f"{{{LICENSE_NS}}}Localization")
	if found is not None and (found.text or "").strip():
		return False
	if found is None:
		found = etree.Element(f"{{{LICENSE_NS}}}Localization")
		after = info.find(f"{{{LICENSE_NS}}}ExpireDate")
		if after is None:
			after = info.find(f"{{{LICENSE_NS}}}LicenseOwner")
		after.addnext(found)
	found.text = LOCALIZATION
	return True


def generate(spec: Spec, key_xml: str, license_id: str | None = None) -> bytes:
	"""The signed licence as a file: UTF-8 with a byte order mark and indented, like the one of the generator."""
	root = build_document(spec, license_id or str(uuid.uuid4()))
	ensure_localization(root, spec)
	sign(root, load_private_key(key_xml))
	etree.indent(root, space="  ")
	return b"\xef\xbb\xbf" + etree.tostring(root, encoding="utf-8")


# The order ---------------------------------------------------------------------------------------------------


def settings():
	return frappe.get_cached_doc(SETTINGS)


def license_version() -> str:
	return (settings().get("license_version") or "").strip()


def license_key() -> str:
	"""The private key as XML. A value that is saved through the API of Frappe comes back with its angle
	brackets escaped (&lt;RSAKeyValue&gt;), so it is unescaped here."""
	value = settings().get_password("license_signing_key", raise_exception=False) or ""
	return html.unescape(value).strip()


def hosted_rental(order, paid_at: datetime | None = None, planning: bool = False) -> Rental | None:
	"""The terms of the rental licence of the order, or None when it is not a hosted rental: the order has a server
	address AND the hosting is switched on. An older rental order and the "off" mode are left as they always were.
	`paid_at` is the moment of the payment (UTC, no zone); the paid period counts from it and not from the time of the
	call (hosting/plan.py: a new server, one more month, or added seats). Only `planning` (the making of the licence of a payment)
	takes the lock of the server and writes the moment of the payment; a read-only render uses what the order kept."""
	if not order.get("hosting_subdomain"):
		return None
	from fossdoc_shop.hosting import plan, store

	config = store.settings()
	if not config["enabled"]:
		return None
	paid_at = paid_at or order.get("hosting_paid_at") or datetime.now(timezone.utc).replace(tzinfo=None)
	made = plan.compute(order, paid_at, write=planning)
	if made is None:
		if (
			not planning
		):  # a render of an order that kept no plan: the users of its lines, no dates, no lock, no write
			return Rental(
				months=config["rental_months"], paid_at=paid_at, buffer=config["licence_buffer_months"]
			)
		return None  # no licence can be made for this order (hosting/plan.py): it is left to the owner, who is told
	rental = Rental(
		months=config["rental_months"],
		paid_at=paid_at,
		paid_until=made.paid_until,
		buffer=config["licence_buffer_months"],
		expires=made.expires,
		users=made.seats,
	)
	rental.plan = made
	return rental


def order_spec(order, paid_at: datetime | None = None, planning: bool = False) -> Spec | None:
	version = license_version()
	if not version or not license_key():
		return None
	lines = [{"item_code": row.item_code, "qty": row.qty} for row in order.get("items") or []]
	owner = order.get("customer_name") or order.get("customer") or ""
	rental = hosted_rental(order, paid_at, planning)
	if rental and any(line["item_code"] == RENT_SEAT for line in lines):
		owner = order.get("hosting_org_name") or owner
	return spec_from_lines(lines, owner, version, rental)


# Frappe stores a second private file of the same name on its disk under the name plus six characters of the content
# hash (License706c56.xml) and keeps that in `file_name`: so the licences of several orders are not all "License.xml".
LICENSE_FILE_PATTERN = r"^License([0-9a-f]{6})?\.xml$"


def issued_file(order_name: str, for_update: bool = False) -> str | None:
	"""The File of the licence of the order, if one was made (the first one, if there ever were two). `for_update` reads
	the latest committed rows (a locking read), not the snapshot of the transaction: the check of `issue_for_order`
	must see a file that another connection has just committed."""
	rows = frappe.db.sql(
		"SELECT name FROM `tabFile` WHERE attached_to_doctype = 'Sales Order' AND attached_to_name = %s"
		" AND file_name REGEXP %s ORDER BY creation, name LIMIT 1" + (" FOR UPDATE" if for_update else ""),
		(order_name, LICENSE_FILE_PATTERN),
	)
	return rows[0][0] if rows else None


def file_bytes(name: str) -> bytes:
	"""The bytes of a File as they lie on the disk. `File.get_content` decodes a text file, and Frappe 16 decodes it as
	utf-8-sig, which drops the byte order mark that a licence starts with (the server loads the file with it)."""
	file = frappe.get_doc("File", name)
	file.validate_file_url()
	with open(file.get_full_path(), "rb") as stored:
		return stored.read()


def issue_for_order(order_name: str, paid_at: datetime | None = None) -> str | None:
	"""Make the licence of a paid order, attach it to the order (private) and write its parameters into the
	terms of the order. Returns the name of the File, or None when the order is left to a manager.

	`paid_at` is the moment of the payment in UTC (the hook passes it; a later call reads the one that the order
	kept). It is claimed first: the row of the order is locked (the second caller waits for the first one's
	commit) and the existing file is looked for with a locking read, so two first calls at once cannot attach two
	different files (every call signs a new document with a new ID)."""
	existing = issued_file(order_name)
	if existing:
		return existing
	frappe.db.sql("SELECT name FROM `tabSales Order` WHERE name = %s FOR UPDATE", (order_name,))
	existing = issued_file(order_name, for_update=True)
	if existing:
		return existing
	order = frappe.get_doc("Sales Order", order_name)
	if paid_at is None:
		paid_at = order.get("hosting_paid_at")
	spec = order_spec(order, paid_at, planning=True)
	if spec is None:
		if order.get("hosting_action") == "update-licence":
			order.add_comment(
				"Comment",
				"No licence could be made for this payment: the owner decides.",
			)
		return None
	content = generate(spec, license_key())
	file = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": LICENSE_FILE,
			"attached_to_doctype": "Sales Order",
			"attached_to_name": order_name,
			"is_private": 1,
			"content": content,
		}
	).insert(ignore_permissions=True)
	lines = spec.lines()
	if spec.plan is not None:
		from fossdoc_shop.hosting import plan as plans
		from fossdoc_shop.hosting import status

		plans.keep(order_name, spec.plan)  # the seats and the paid end after this order stay on the order
		lines.append(status.paid_text(order, spec.plan))
	text = "<br>".join(["<b>" + _("Ліцензія FossDoc") + "</b>", *lines])
	frappe.db.set_value("Sales Order", order_name, "terms", text, update_modified=False)
	return file.name


def license_info(doc) -> dict:
	"""For the template of the letter: has the order of this Payment Request a licence, and what does it say."""
	if doc.get("reference_doctype") != "Sales Order" or not doc.get("reference_name"):
		return {"issued": False, "lines": []}
	name = doc.get("reference_name")
	if not issued_file(name):
		return {"issued": False, "lines": []}
	spec = order_spec(frappe.get_doc("Sales Order", name))
	return {"issued": True, "lines": spec.lines() if spec else []}


# The demo ------------------------------------------------------------------------------------------------------


def demo_spec(owner: str, now: datetime | None = None) -> Spec | None:
	"""The licence of the demo for a person, or None while the version or the key is not in the settings."""
	version = license_version()
	if not version or not license_key():
		return None
	row = settings()
	months = int(row.get("demo_months") or 6)
	start = now or frappe.utils.now_datetime()
	return Spec(
		owner=owner,
		users=int(row.get("demo_users") or 5),
		version=version,
		ecp_users=int(row.get("demo_ecp_users") or 0),
		tags=list(DEMO_TAGS),
		expires=frappe.utils.add_months(start, months).replace(microsecond=0),
		profile="demo",
	)


def expiry_of(content: bytes) -> datetime | None:
	"""The end of a licence file, or None when the file has none or is not a licence."""
	try:
		root = etree.fromstring(content.removeprefix(b"\xef\xbb\xbf"))
		text = root.findtext(f"{{{LICENSE_NS}}}Info/{{{LICENSE_NS}}}ExpireDate")
		return datetime.strptime(text, EXPIRE_FORMAT) if text else None
	except (etree.XMLSyntaxError, ValueError):
		return None


def demo_license(lead: str, owner: str, now: datetime | None = None) -> dict | None:
	"""The demo licence of a Lead: the one it has while it lasts (the demo cannot be prolonged by asking again),
	else a new one, which is attached to the Lead (private) with a note. None when the shop cannot sign one."""
	now = now or frappe.utils.now_datetime()
	files = frappe.get_all(
		"File",
		# Frappe names a second file of a document License<hash>.xml, so every licence of the Lead is found by the pattern
		filters={
			"attached_to_doctype": "Lead",
			"attached_to_name": lead,
			"file_name": ["like", "License%.xml"],
		},
		fields=["name"],
		order_by="creation desc",
		limit_page_length=0,
	)
	for row in files:
		content = file_bytes(row.name)
		expires = expiry_of(content)
		if expires and expires > now:
			root = etree.fromstring(content.removeprefix(b"\xef\xbb\xbf"))
			ns = {"l": LICENSE_NS}
			return {
				"content": content,
				"expires": expires,
				"users": int(root.findtext("l:MaxUserAccounts", namespaces=ns) or 0),
				"owner": root.findtext("l:Info/l:LicenseOwner", namespaces=ns) or owner,
				"new": False,
			}
	spec = demo_spec(owner, now)
	if spec is None:
		return None
	license_id = str(uuid.uuid4())
	content = generate(spec, license_key(), license_id)
	frappe.get_doc(
		{
			"doctype": "File",
			"file_name": LICENSE_FILE,
			"attached_to_doctype": "Lead",
			"attached_to_name": lead,
			"is_private": 1,
			"content": content,
		}
	).insert(ignore_permissions=True)
	frappe.get_doc("Lead", lead).add_comment(
		"Comment",
		f"Демо-ліцензія FossDoc {spec.version}: {spec.owner}, користувачів {spec.users}, "
		f"до {spec.expires.strftime(EXPIRE_FORMAT)}, ID {license_id}",
	)
	return {
		"content": content,
		"expires": spec.expires,
		"users": spec.users,
		"owner": spec.owner,
		"new": True,
	}
