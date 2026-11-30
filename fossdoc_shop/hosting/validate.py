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


def _syntax_rule(value: str, length_ok) -> int | None:
	"""Rules 1 to 5 of section 4 in order. The length rule is a parameter: a tenant domain has 4 to 64 characters, the
	domain of an e-mail address only a minimum of 4 (24.7, tenant-hosting.md 4.2 point 5)."""
	if not isinstance(value, str) or not _CHARS.fullmatch(value):
		return 1
	if not length_ok(len(value)):
		return 2
	labels = value.split(".")
	if len(labels) < 2 or any(not 1 <= len(x) <= MAX_LABEL or not _LABEL.fullmatch(x) for x in labels):
		return 3
	if not labels[-1][0].isalpha():
		return 4
	if any(x[2:4] == "--" and not x.startswith("xn--") for x in labels):
		return 5
	return None


def domain_rule(domain: str) -> int | None:
	"""The number of the FIRST rule of section 4 that the domain breaks (1 to 8), None when it is valid."""
	rule = _syntax_rule(domain, lambda n: MIN_DOMAIN <= n <= MAX_DOMAIN)
	if rule is not None:
		return rule
	labels = domain.split(".")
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

	`NOT_ONE_LABEL` (0) when the value is empty or holds a dot: the input is one label.
	"""
	if not isinstance(name, str):
		return 1
	if name == "" or "." in name:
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


def org_name_rule(value: str) -> int | None:
	"""The number of the FIRST rule of 24.7 that a NORMALISED organisation name breaks, None when it is valid. The
	numbers and their order are those of `[org_name]` of prod/init-vectors.txt: 1 length 2 to 100, 2 the Basic
	Multilingual Plane (no lone surrogate), 3 no control, format or bidirectional control character, 4 letters, digits
	and the allowed marks, 5 NFC, 6 no leading or trailing space, 7 no double space, 8 not only digits."""
	if not isinstance(value, str):
		return 4
	if not ORG_MIN <= len(value) <= ORG_MAX:
		return 1
	if any(0xD800 <= ord(c) <= 0xDFFF or ord(c) > 0xFFFF for c in value):
		return 2
	if any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in value):
		return 3
	for c in value:
		category = unicodedata.category(c)
		if not (category.startswith("L") or category == "Nd" or c in ORG_PUNCTUATION):
			return 4
	if unicodedata.normalize("NFC", value) != value:
		return 5
	if value[0] == " " or value[-1] == " ":
		return 6
	if "  " in value:
		return 7
	if all(unicodedata.category(c) == "Nd" for c in value):
		return 8
	return None


_ORG_REASON = {
	1: ORG_LENGTH,
	2: ORG_BMP,
	3: ORG_CHARACTERS,
	4: ORG_CHARACTERS,
	5: ORG_CHARACTERS,
	6: ORG_SPACES,
	7: ORG_SPACES,
	8: ORG_DIGITS,
}


def org_name_problem(value: str) -> str | None:
	"""The reason a NORMALISED organisation name is refused (one of the ORG_* words), None when it is valid."""
	rule = org_name_rule(value)
	return None if rule is None else _ORG_REASON[rule]


# admin_email (24.7)
EMAIL_MAX = 254
EMAIL_LOCAL_MAX = 64
EMAIL_DOMAIN_MIN = 4
_LOCAL = re.compile(r"[A-Za-z0-9._%+-]+")


def admin_email_rule(value: str) -> str | None:
	"""The id of the FIRST rule of 24.7 that an address breaks, None when it is valid. The ids and their order are
	those of `[email]` of prod/init-vectors.txt: 1 length 1 to 254, 2 printable ASCII without a space, 3 no display
	name, brackets, quotes or comment, 4 exactly one `@` with both parts, 5 local part at most 64, 6 local part only
	`[A-Za-z0-9._%+-]`, 7 no leading, trailing or doubled dot in it, 8.1 to 8.5 the domain by rules 1 to 5 of section 4
	with a minimum of 4 characters and no upper bound of 64 (only the 254 of the whole address limits it)."""
	if not isinstance(value, str) or not 1 <= len(value) <= EMAIL_MAX:
		return "1"
	if any(not 0x21 <= ord(c) <= 0x7E for c in value):
		return "2"
	if any(c in '<>"()' for c in value):
		return "3"
	if value.count("@") != 1:
		return "4"
	local, domain = value.split("@")
	if not local or not domain:
		return "4"
	if len(local) > EMAIL_LOCAL_MAX:
		return "5"
	if not _LOCAL.fullmatch(local):
		return "6"
	if local.startswith(".") or local.endswith(".") or ".." in local:
		return "7"
	rule = _syntax_rule(domain, lambda n: n >= EMAIL_DOMAIN_MIN)
	return None if rule is None else f"8.{rule}"


def admin_email_valid(value: str) -> bool:
	"""ONE address `local@domain` (see `admin_email_rule`): no display name, no brackets, no quoted local part."""
	return admin_email_rule(value) is None
