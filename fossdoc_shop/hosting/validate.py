"""The rules of the hosting side for a tenant name, an organisation name and an administrator e-mail.

Pure Python (no Frappe): the same rules are tested on every line of the shared vector file. The source of the
rules is `docs/tenant-hosting.md` of tasmail/fossdoc-infra, section 4 (a domain) and section 24.7 (the init file).
A value is checked as typed: upper case is refused, not folded, and nothing is trimmed (only the browser form
lower-cases and trims). The one normalisation is that of `org_name` (`normalise_org_name`).
"""

import re
import unicodedata

PLATFORM_ZONE = "fossdoc.com"
# Rule 6 (D18): `<name>.fossdoc.com` for these names, the apex and everything under them is not for a tenant.
RESERVED_NAMES = (
	"www",
	"shop",
	"qa",
	"staging",
	"mail",
	"docs",
	"api",
	"admin",
	"mx",
	"smtp",
	"imap",
	"git",
	"ns1",
	"ns2",
	"status",
)
# Rule 7: the first label must not be one of these (Docker writes it into /etc/hosts of the container).
FORBIDDEN_FIRST_LABELS = (
	"mysql",
	"server",
	"web",
	"mailrelay",
	"iiop-gateway",
	"iiop-upstream",
	"edge",
	"localhost",
	"fossdoc-mysql",
)
MIN_FIRST_LABEL = 5  # rule 8
MIN_DOMAIN = 4  # rule 2
MAX_DOMAIN = 64  # rule 2
MAX_LABEL = 63  # rule 3
NOT_ONE_LABEL = 0  # the `subdomain` input is ONE label: "no dot" (24.7), not a numbered rule of section 4

_CHARS = re.compile(r"[a-z0-9.\-]*")  # rule 1; fullmatch, so a trailing newline is refused (not `$`)
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")  # rule 3; the length is checked apart


def domain_rule(domain: str) -> int | None:
	"""The number of the FIRST rule of section 4 that the domain breaks (1 to 8), None when it is valid."""
	if not isinstance(domain, str) or not _CHARS.fullmatch(domain):
		return 1
	if not MIN_DOMAIN <= len(domain) <= MAX_DOMAIN:
		return 2
	labels = domain.split(".")
	if len(labels) < 2 or any(not 1 <= len(x) <= MAX_LABEL or not _LABEL.fullmatch(x) for x in labels):
		return 3
	if not labels[-1][0].isalpha():
		return 4
	if any(x[2:4] == "--" and not x.startswith("xn--") for x in labels):
		return 5
	if domain == PLATFORM_ZONE or any(
		domain == f"{name}.{PLATFORM_ZONE}" or domain.endswith(f".{name}.{PLATFORM_ZONE}")
		for name in RESERVED_NAMES
	):
		return 6
	if labels[0] in FORBIDDEN_FIRST_LABELS:
		return 7
	if len(labels[0]) < MIN_FIRST_LABEL:
		return 8
	return None


def subdomain_rule(name: str) -> int | None:
	"""The first rule that the tenant name (the first label of `<name>.fossdoc.com`) breaks, None when valid.

	`NOT_ONE_LABEL` (0) when the value holds a dot: the input is one label.
	"""
	if not isinstance(name, str):
		return 1
	if "." in name:
		return NOT_ONE_LABEL
	return domain_rule(f"{name}.{PLATFORM_ZONE}")


def is_valid_subdomain(name: str) -> bool:
	return subdomain_rule(name) is None


def derived_domain(name: str) -> str:
	return f"{name}.{PLATFORM_ZONE}"


# org_name (24.7): normalised before the check, so that the typographic marks of Ukrainian names are accepted.
_TO_APOSTROPHE = {c: "'" for c in "\u2019\u2018\u201b\u2032\u02bc`"}
_TO_QUOTE = {"«": '"', "»": '"', "„": '"', "“": '"', "”": '"'}
_ORG_TABLE = str.maketrans({**_TO_APOSTROPHE, **_TO_QUOTE})
ORG_PUNCTUATION = " .,-'\"&()/№"  # space and .,-'"&()/№
ORG_MIN = 2
ORG_MAX = 100

# the reason words of a refused org_name
ORG_LENGTH = "length"
ORG_CHARACTERS = "characters"
ORG_BMP = "bmp"
ORG_SPACES = "spaces"
ORG_DIGITS = "digits"


def normalise_org_name(value: str) -> str:
	"""NFC, then the typographic apostrophes (U+2019, U+2018, U+201B, U+2032, U+02BC and the grave accent) to `'` and the quotes
	(U+00AB, U+00BB, U+201E, U+201C, U+201D) to `"`. The customer is shown the result."""
	return unicodedata.normalize("NFC", value).translate(_ORG_TABLE)


def org_name_problem(value: str) -> str | None:
	"""The reason a NORMALISED organisation name is refused (one of the ORG_* words), None when it is valid."""
	if not isinstance(value, str) or unicodedata.normalize("NFC", value) != value:
		return ORG_CHARACTERS
	if any(ord(c) > 0xFFFF for c in value):
		return ORG_BMP
	if not ORG_MIN <= len(value) <= ORG_MAX:
		return ORG_LENGTH
	for c in value:
		category = unicodedata.category(c)
		if not (category.startswith("L") or category == "Nd" or c in ORG_PUNCTUATION):
			return ORG_CHARACTERS
	if value != value.strip(" ") or "  " in value:
		return ORG_SPACES
	if all(unicodedata.category(c) == "Nd" for c in value):
		return ORG_DIGITS
	return None


# admin_email (24.7)
EMAIL_MAX = 254
EMAIL_LOCAL_MAX = 64
_LOCAL = re.compile(r"[A-Za-z0-9._%+-]+")


def admin_email_valid(value: str) -> bool:
	"""ONE address `local@domain`: at most 254 characters, the local part 1 to 64 of `[A-Za-z0-9._%+-]` without a
	leading, trailing or doubled dot, the domain by rules 1 to 5 of section 4. No display name, no brackets."""
	if not isinstance(value, str) or len(value) > EMAIL_MAX or value.count("@") != 1:
		return False
	local, domain = value.split("@")
	if not 1 <= len(local) <= EMAIL_LOCAL_MAX or not _LOCAL.fullmatch(local):
		return False
	if local.startswith(".") or local.endswith(".") or ".." in local:
		return False
	rule = domain_rule(domain)
	return rule is None or rule > 5
