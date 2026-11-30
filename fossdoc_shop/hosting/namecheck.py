"""The checks of a server name that the rules of `validate` do not cover: the reserved names of the settings and the
live DNS check (plan 3).

Pure Python (no Frappe): the resolver is a parameter, so the tests never touch the network.

The DNS check: the hosts have no wildcard record, so a name that is free has no answer and a name that answers (an
A, an AAAA or a CNAME record, which the system resolver follows) is taken. A failure of the lookup (a timeout, a
server that does not answer) says nothing about the name: it is NOT a rejection, the name is kept and the order is
marked for the owner (`UNKNOWN`). A CNAME that points nowhere looks like a free name to a system resolver; the host
refuses such a record in its own preflight, so it is caught there.
"""

import re
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout

from fossdoc_shop.hosting import validate

# the names that are reserved besides the ones of the hosting (validate.RESERVED_NAMES): the owner edits the list
DEFAULT_RESERVED = ("forum", "site-qa")
FREE, TAKEN, UNKNOWN = "free", "taken", "unknown"
RESERVED = "reserved"
RESERVED_RULE = 6  # the number of the rule "reserved platform name" of section 4 (validate.domain_rule)
OK = "ok"
TIMEOUT_SECONDS = 3
MAX_LOOKUPS = 8  # lookups that may be in flight at once: a hung resolver must not pile up threads
_slots = threading.BoundedSemaphore(MAX_LOOKUPS)
_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
# the answers of getaddrinfo that mean "there is no such name" (the others are a failure of the lookup)
_NO_NAME = tuple(
	code for code in (getattr(socket, n, None) for n in ("EAI_NONAME", "EAI_NODATA")) if code is not None
)


def parse_names(value) -> tuple[str, ...]:
	"""The names of the setting: one per line (a comma works too), lower-cased, only valid labels, without repeats. A
	setting that was never saved (None) is the default list; a saved empty one is empty."""
	if value is None:
		return DEFAULT_RESERVED
	found = []
	for item in re.split(r"[\s,;]+", str(value)):
		item = item.strip().lower()
		if item and _NAME.fullmatch(item) and item not in found:
			found.append(item)
	return tuple(found)


def invalid_names(value) -> list[str]:
	"""The entries of the setting that are not a name label (for the check on save)."""
	return [
		item
		for item in re.split(r"[\s,;]+", str(value or ""))
		if item and not _NAME.fullmatch(item.strip().lower())
	]


def is_reserved(subdomain: str, extra=()) -> bool:
	"""A name of the owner's list, or one that the hosting reserves (the rule 6 of the validator, which also covers
	the subtree of a reserved name)."""
	return subdomain in extra or validate.subdomain_rule(subdomain) == RESERVED_RULE


def lookup(domain: str) -> str:
	"""The real resolver: FREE (no such name), TAKEN (it has an address) or UNKNOWN (the lookup failed or was too
	slow). One lookup is limited in time; a late answer is dropped."""
	if not _slots.acquire(blocking=False):
		return UNKNOWN  # too many lookups hang already: say nothing about the name
	pool = ThreadPoolExecutor(max_workers=1)
	try:
		# the FQDN with a trailing dot: no search domain of the machine is tried, so `acme.fossdoc.com.<search>` cannot
		# answer for a free name
		future = pool.submit(socket.getaddrinfo, domain.rstrip(".") + ".", None)
		future.add_done_callback(
			lambda _: _slots.release()
		)  # the slot is free when the lookup ends, not when we stop waiting
		try:
			return TAKEN if future.result(timeout=TIMEOUT_SECONDS) else FREE
		except FutureTimeout:
			return UNKNOWN
		except socket.gaierror as error:
			return FREE if error.errno in _NO_NAME else UNKNOWN
		except Exception:  # noqa: BLE001 - whatever the system resolver does, it must not reject a customer
			return UNKNOWN
	finally:
		pool.shutdown(wait=False)


def live(subdomain: str, resolver=None) -> str:
	"""FREE, TAKEN or UNKNOWN for `<subdomain>.fossdoc.com`; `resolver(domain)` returns one of them."""
	answer = (resolver or lookup)(validate.derived_domain(subdomain))
	return answer if answer in (FREE, TAKEN) else UNKNOWN


def check(subdomain: str, extra=(), resolver=None) -> str:
	"""`reserved` (a name that is never offered), `taken` (it answers in DNS), `unknown` (the lookup failed: keep the
	name and tell the owner) or `ok`."""
	if is_reserved(subdomain, extra):
		return RESERVED
	state = live(subdomain, resolver)
	return {TAKEN: TAKEN, UNKNOWN: UNKNOWN}.get(state, OK)
