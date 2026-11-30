"""A fake hosting side for the tests of the hand-over: a transport with an inbox that checks what the real host's
ingest will check (names, sizes, the init JSON), scripted answers, and a record of every call. It is also what the
next step's Automatic transport is tested against."""

import json
import re

from fossdoc_shop.hosting import package, transport

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


class FakeTransport(transport.Transport):
	"""`prepare` puts the files into `inbox` (a same name with the same bytes is a no-op, with other bytes it is
	refused); `launch` records the inputs. `script` maps a call name to a list of answers (a Result or an exception
	to raise) that are used in order; when the list is empty the call succeeds."""

	name = "fake"
	launches = True

	def __init__(self, script=None, inbox=None):
		self.script = {key: list(value) for key, value in (script or {}).items()}
		self.inbox = inbox if inbox is not None else {}
		self.calls = []  # (call, order_ref)
		self.launched = []  # the inputs of every launch (names and words only)
		self.violations = []

	def scripted(self, call):
		queue = self.script.get(call)
		if queue:
			answer = queue.pop(0)
			if isinstance(answer, BaseException):
				raise answer
			return answer
		return None

	def prepare(self, pack):
		self.calls.append(("prepare", pack.order_ref))
		answer = self.scripted("prepare")
		if answer:
			return answer
		self.check(pack)
		for name, data in pack.files().items():
			if name in self.inbox and self.inbox[name] != data:
				return transport.Result(transport.REFUSED, "same_name_other_bytes")
			self.inbox[name] = data
		return transport.Result(transport.OK)

	def launch(self, pack):
		self.calls.append(("launch", pack.order_ref))
		answer = self.scripted("launch")
		if answer:
			return answer
		self.launched.append(dict(pack.inputs()))
		return transport.Result(transport.OK)

	def status(self, pack):
		self.calls.append(("status", pack.order_ref))
		return self.scripted("status") or transport.Result(transport.OK, state=transport.RUNNING)

	def check(self, pack):
		"""What the ingest of the host checks; a violation is kept so that a test can assert there is none."""
		for name, data in pack.files().items():
			if not NAME.fullmatch(name):
				self.violations.append(("name", name))
			limit = package.MAX_LICENCE if name == pack.licence_name else package.MAX_INIT
			if len(data) > limit:
				self.violations.append(("size", name))
		if pack.init is not None:
			value = json.loads(pack.init.decode("utf-8"))
			if sorted(value) != ["admin_email", "org_name"]:
				self.violations.append(("schema", pack.init_name))
