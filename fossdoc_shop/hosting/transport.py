"""The Transport interface of the hand-over (plan 4.4) and its Manual implementation.

A transport puts the package where the host reads it (`prepare`, idempotent), starts the deploy (`launch`) and tells
where the deploy is (`status`). Its answers are the three words of the plan: `ok`, `failed` (clear: nothing was
started, may be tried again) and `unknown` (the outcome is not known: never resent by itself); `refused` is a clear
answer of the host that it will not take the name (the shop maps the host's code to it). The Automatic transport is
not here (it is the next step): `automatic` is a switch of the settings that has no transport to point at yet, and
until one is registered the order is handled as Manual and the owner is told.
"""

from dataclasses import dataclass

OK = "ok"
FAILED = "failed"
UNKNOWN = "unknown"
REFUSED = "refused"

# the states that `status` reports
RUNNING = "running"
DONE = "done"


@dataclass(frozen=True)
class Result:
	kind: str
	code: str = ""  # a word for the owner and the log; never a value of the package
	state: str = ""  # `status` only: running | done | failed | unknown
	not_sent: bool = (
		False  # an `unknown` launch that certainly sent nothing: it is marked at once, not waited for
	)

	@property
	def ok(self) -> bool:
		return self.kind == OK


class Transport:
	name = ""
	# whether the shop itself starts the deploy after `prepare`; the Manual transport leaves it to the owner
	launches = False

	def prepare(self, package) -> Result:
		raise NotImplementedError

	def launch(self, package) -> Result:
		raise NotImplementedError

	def status(self, package) -> Result:
		raise NotImplementedError


class ManualTransport(Transport):
	"""The owner hands the package over: the desk page shows the files and the values, the owner copies them, starts the
	deploy and marks the result on the page (`handover.mark`). Nothing is sent from the shop."""

	name = "manual"
	launches = False

	def prepare(self, package) -> Result:
		return Result(OK, "manual")

	def launch(self, package) -> Result:
		return Result(OK, "manual")

	def status(self, package) -> Result:
		return Result(UNKNOWN, "manual", state=UNKNOWN)  # the owner's mark is the only answer


# the implementations by the value of `Hosting Settings.transport`; the Automatic one is `automatic.AutomaticTransport`
REGISTRY: dict[str, type[Transport]] = {"manual": ManualTransport}


def get_transport(configured: str = "manual") -> tuple[Transport, bool]:
	"""The transport of the setting and whether the choice had to fall back to Manual (a setting that names a
	transport that does not exist or is not ready is flagged to the owner, never silently ignored). The automatic one is
	not ready without a token and a good key of the host."""
	if configured == "automatic" and "automatic" not in REGISTRY:
		from fossdoc_shop.hosting import automatic

		return (
			(automatic.AutomaticTransport(), False) if automatic.configured() else (ManualTransport(), True)
		)
	implementation = REGISTRY.get(configured or "manual")
	if implementation is None:
		return ManualTransport(), True
	return implementation(), False
