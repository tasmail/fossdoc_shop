"""The Automatic transport (plan 4.4, handover sections 1b to 3): the order that is sent, the dispatch, the follow-up of
the run, the delete, the notes to the owner and what must never leak. No network: GitHub is a fake (a scripted client for
the flow, a scripted `send` for the HTTP client), and the key of the host is a key whose identity the test holds."""

import base64
import json
import socket
import threading
import time
from datetime import timedelta
from unittest.mock import patch

import frappe
import pyrage
from frappe.tests.utils import FrappeTestCase

from fossdoc_shop.hosting import (
	automatic,
	cart,
	desk,
	github,
	handover,
	namecheck,
	package,
	state,
	store,
	transport,
)
from fossdoc_shop.tests.hosting_case import ADMIN, HostedCase

TOKEN = "ghp_TOKEN-THAT-MUST-NEVER-BE-SEEN"
REPO = "tasmail/fossdoc-infra"
RUN = "4242"
RUN_URL = f"https://github.com/{REPO}/actions/runs/{RUN}"
LICENCE = b'<License xmlns="urn:x"><Info><LicenseOwner>Acme</LicenseOwner><Localization>uk-UA</Localization></Info></License>'


class FakeClient:
	"""A scripted client of GitHub: `script[call]` is a list of answers (a value or an exception) used in order; when it
	is empty the call gives its default."""

	def __init__(self, script=None):
		self.script = {k: list(v) for k, v in (script or {}).items()}
		self.calls = []

	def answer(self, call, default):
		queue = self.script.get(call)
		if queue:
			value = queue.pop(0)
			if isinstance(value, BaseException):
				raise value
			return value
		return default

	def dispatch(self, inputs, ref="main"):
		self.calls.append(("dispatch", inputs))
		return self.answer("dispatch", (RUN, RUN_URL))

	def find_run(self, name):
		self.calls.append(("find_run", name))
		return self.answer("find_run", None)

	def get_run(self, run_id):
		self.calls.append(("get_run", run_id))
		return self.answer("get_run", ("in_progress", ""))

	def delete_run(self, run_id):
		self.calls.append(("delete_run", run_id))
		return self.answer("delete_run", None)

	def named(self, call):
		return [value for name, value in self.calls if name == call]


class TestOrderBlob(FrappeTestCase):
	def pack(self, **changes):
		values = {
			"order_ref": "SAL-ORD-2026-00001",
			"subdomain": "acme-docs",
			"org_name": "Acme",
			"admin_email": "buyer@example.org",
			"licence": LICENCE,
		}
		return package.build_package(**{**values, **changes})

	def test_the_order_has_exactly_the_keys_of_the_contract_and_no_others(self):
		made = self.pack()

		order = automatic.build_order(made, automatic.admin_email_of(made))

		self.assertEqual(
			sorted(order), ["admin_email", "domain", "licence_b64", "licence_name", "order", "v"]
		)
		self.assertEqual(
			(order["v"], order["order"], order["domain"]), (1, "SAL-ORD-2026-00001", "acme-docs.fossdoc.com")
		)
		self.assertEqual(order["licence_name"], "SAL-ORD-2026-00001.xml")
		self.assertEqual(base64.b64decode(order["licence_b64"]), LICENCE)
		self.assertEqual(order["admin_email"], "buyer@example.org")

	def test_an_update_of_a_licence_has_no_admin_email(self):
		made = self.pack(new_name=False, org_name="", admin_email="")

		order = automatic.build_order(made, automatic.admin_email_of(made))

		self.assertEqual(sorted(order), ["domain", "licence_b64", "licence_name", "order", "v"])

	def test_the_blob_is_age_then_base64_and_only_the_holder_of_the_key_reads_it(self):
		identity = pyrage.x25519.Identity.generate()
		key = str(identity.to_public())
		other = pyrage.x25519.Identity.generate()
		made = self.pack()
		order = automatic.build_order(made, "buyer@example.org")

		blob = automatic.encrypt(order, key)

		self.assertNotIn("buyer@example.org", blob)
		self.assertNotIn("Acme", blob)
		cipher = base64.b64decode(blob, validate=True)
		self.assertEqual(json.loads(pyrage.decrypt(cipher, [identity])), order)
		with self.assertRaises(Exception):  # noqa: B017 - pyrage raises its own error type
			pyrage.decrypt(cipher, [other])

	def test_the_default_key_of_the_host_is_a_valid_age_key_and_a_wrong_one_is_not(self):
		self.assertTrue(automatic.valid_public_key(store.default_of("order_public_key")))
		for bad in ("", "age1", "ssh-ed25519 AAAA", "x" * 62, None):
			self.assertFalse(automatic.valid_public_key(bad), bad)

	def test_the_licence_is_refused_when_it_is_big_empty_broken_or_without_the_language(self):
		with_language = automatic.licence_problem
		self.assertIsNone(with_language(LICENCE))
		self.assertIsNone(
			with_language(b"\xef\xbb\xbf" + LICENCE)
		)  # the file of the generator has a byte order mark
		self.assertEqual(with_language(b""), "licence_size")
		self.assertEqual(with_language(LICENCE.ljust(automatic.MAX_LICENCE + 1)), "licence_size")
		self.assertIsNone(with_language(LICENCE.ljust(automatic.MAX_LICENCE)))
		self.assertEqual(with_language(b"<License"), "licence_xml")
		for bad in (
			b"<License><Info><LicenseOwner>A</LicenseOwner></Info></License>",
			b"<License><Info><Localization>en-US</Localization></Info></License>",
			b"<License><Info><Localization></Localization></Info></License>",
			b"<License><Localization>uk-UA</Localization></License>",  # not inside Info
		):
			self.assertEqual(with_language(bad), "localization", bad)

	def test_what_the_host_would_refuse_is_found_before_a_dispatch(self):
		config = {"order_public_key": store.default_of("order_public_key")}

		self.assertIsNone(automatic.problem_of(self.pack(), config))
		for ref in ("-bad", "has space", "x" * 65, ""):
			self.assertEqual(automatic.problem_of(self.pack(order_ref=ref), config), "order_ref", ref)
		self.assertEqual(automatic.problem_of(self.pack(), {"order_public_key": "nope"}), "public_key")

	def test_the_masked_address_keeps_the_first_letter_and_the_domain_only(self):
		self.assertEqual(automatic.mask_email("buyer@example.org"), "b***@example.org")
		self.assertEqual(automatic.mask_email("nonsense"), "***")

	def test_the_run_has_the_name_the_workflow_gives_it(self):
		self.assertEqual(
			automatic.run_name("deploy", "acme-docs.fossdoc.com", "SAL-1"),
			"deploy-tenant PRODUCTION deploy acme-docs.fossdoc.com SAL-1",
		)


class TestHttpClient(FrappeTestCase):
	"""The client of GitHub with a scripted `send`: the answers 204, 200, 401, 403, 404, 422, 500 and no answer."""

	def client(self, *answers):
		self.sent = []
		queue = list(answers)

		def send(method, url, headers, payload=None, timeout=0):
			self.sent.append((method, url, headers, payload))
			answer = queue.pop(0)
			if isinstance(answer, BaseException):
				raise answer
			return answer

		return github.Client(TOKEN, REPO, "deploy-tenant.yml", transport=send)

	def test_the_dispatch_goes_to_the_workflow_with_the_ref_the_details_flag_and_the_inputs(self):
		client = self.client((204, None))

		self.assertEqual(client.dispatch({"action": "deploy", "order": "blob"}), (None, None))

		method, url, headers, payload = self.sent[0]
		self.assertEqual(method, "POST")
		self.assertEqual(
			url, f"https://api.github.com/repos/{REPO}/actions/workflows/deploy-tenant.yml/dispatches"
		)
		self.assertEqual(
			payload,
			{"ref": "main", "return_run_details": True, "inputs": {"action": "deploy", "order": "blob"}},
		)
		self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)

	def test_a_200_with_the_details_gives_the_run_and_its_page(self):
		client = self.client(
			(200, {"workflow_run_id": 777, "html_url": "https://github.com/x/y/actions/runs/777"})
		)
		self.assertEqual(client.dispatch({}), ("777", "https://github.com/x/y/actions/runs/777"))
		client = self.client((200, {"workflow_run_id": 778}))
		self.assertEqual(client.dispatch({}), ("778", f"https://github.com/{REPO}/actions/runs/778"))

	def test_the_refusals_say_the_status_and_a_short_reason_and_never_the_token_or_the_body(self):
		for status, word in ((401, "401"), (403, "403"), (404, "404"), (422, "422")):
			client = self.client((status, {"message": f"secret detail {TOKEN}"}))
			with self.subTest(status), self.assertRaises(github.GitHubError) as caught:
				client.dispatch({"order": "BLOB-VALUE"})
			error = caught.exception
			self.assertEqual((error.status, error.clear), (status, True))
			self.assertIn(word, str(error))
			for secret in (TOKEN, "secret detail", "BLOB-VALUE"):
				self.assertNotIn(secret, str(error) + repr(error))

	def test_a_server_error_and_no_answer_are_not_a_clear_refusal(self):
		for answer in ((500, None), (502, None), github.GitHubError(0)):
			client = self.client(answer)
			with self.assertRaises(github.GitHubError) as caught:
				client.dispatch({})
			self.assertFalse(caught.exception.clear)
		self.assertIn("no answer", str(github.GitHubError(0)))

	def test_a_run_is_found_by_its_name_and_the_newest_with_that_name_wins(self):
		runs = {
			"workflow_runs": [
				{
					"id": 9,
					"display_title": "deploy-tenant PRODUCTION deploy other.fossdoc.com X",
					"html_url": "u9",
				},
				{
					"id": 8,
					"display_title": "deploy-tenant PRODUCTION deploy a.fossdoc.com R1",
					"html_url": "u8",
				},
				{"id": 7, "name": "deploy-tenant PRODUCTION deploy a.fossdoc.com R1"},
			]
		}
		client = self.client((200, runs), (200, {"workflow_runs": []}))

		self.assertEqual(client.find_run("deploy-tenant PRODUCTION deploy a.fossdoc.com R1"), ("8", "u8"))
		self.assertIsNone(client.find_run("deploy-tenant PRODUCTION deploy a.fossdoc.com R1"))
		self.assertIn("event=workflow_dispatch", self.sent[0][1])

	def test_a_run_gives_its_status_and_conclusion_and_a_delete_of_a_missing_run_is_a_delete(self):
		client = self.client(
			(200, {"status": "completed", "conclusion": "success"}), (204, None), (404, None), (403, None)
		)

		self.assertEqual(client.get_run("5"), ("completed", "success"))
		client.delete_run("5")
		client.delete_run("5")  # 404: gone already
		with self.assertRaises(github.GitHubError):
			client.delete_run("5")
		self.assertEqual([call[0] for call in self.sent], ["GET", "DELETE", "DELETE", "DELETE"])
		self.assertTrue(self.sent[1][1].endswith("/actions/runs/5"))


class AutomaticCase(HostedCase):
	"""An order that is paid with the automatic transport on, a client that is scripted, a key that the test holds."""

	def setUp(self):
		super().setUp()
		self.identity = pyrage.x25519.Identity.generate()
		self.configure(
			transport="automatic",
			order_public_key=str(self.identity.to_public()),
			failure_mail="owner-note@example.org",
			handover_attempts=2,
		)
		self.client = FakeClient()
		self.factory = patch.object(automatic, "client_factory", lambda: self.client)
		self.factory.start()
		self.pause = patch.object(automatic, "sleep", lambda seconds: None)
		self.pause.start()
		self.sent = []
		self.mail = patch.object(frappe, "sendmail", lambda **kw: self.sent.append(kw))
		self.mail.start()

	def tearDown(self):
		self.mail.stop()
		self.pause.stop()
		self.factory.stop()
		for field in ("order_public_key", "failure_mail"):
			frappe.db.set_single_value("Hosting Settings", field, None)
		super().tearDown()

	def paid(self, name="tsth-acme", **fields):
		order = self.make_order(name, **fields)
		self.pay(order)
		return order

	def run_row(self, order):
		return self.row(
			order,
			cart.STATE,
			cart.RUN_ID,
			cart.RUN_URL,
			cart.RUN_STATE,
			cart.POLL_AT,
			cart.DISPATCHES,
			cart.DELETE_ATTEMPTS,
			cart.NOTE,
		)

	def blob_of(self, inputs):
		return json.loads(pyrage.decrypt(base64.b64decode(inputs["order"]), [self.identity]))

	def later(self, minutes):
		return state.now() + timedelta(minutes=minutes)


class TestDispatch(AutomaticCase):
	def test_a_paid_order_is_sent_once_with_the_inputs_of_the_contract_and_an_order_that_only_the_host_reads(
		self,
	):
		order = self.paid()

		self.assertEqual(handover.handover(order), "started")

		(inputs,) = self.client.named("dispatch")
		self.assertEqual(sorted(inputs), ["action", "domain", "licence_file", "order", "order_ref"])
		self.assertEqual(
			(inputs["action"], inputs["domain"], inputs["licence_file"], inputs["order_ref"]),
			("deploy", "tsth-acme.fossdoc.com", f"{order}.xml", order),
		)
		blob = self.blob_of(inputs)
		self.assertEqual(sorted(blob), ["admin_email", "domain", "licence_b64", "licence_name", "order", "v"])
		self.assertEqual(
			(blob["order"], blob["admin_email"], blob["licence_name"]), (order, ADMIN, f"{order}.xml")
		)
		from fossdoc_shop import licensing

		raw = frappe.get_doc("File", licensing.issued_file(order)).get_content()
		self.assertEqual(base64.b64decode(blob["licence_b64"]), raw.encode() if isinstance(raw, str) else raw)
		self.assertEqual(automatic.licence_problem(base64.b64decode(blob["licence_b64"])), None)
		row = self.run_row(order)
		self.assertEqual(
			(row[cart.STATE], row[cart.RUN_ID], row[cart.RUN_URL], row[cart.RUN_STATE], row[cart.DISPATCHES]),
			("started", RUN, RUN_URL, "queued", 1),
		)
		self.assertIsNotNone(row[cart.POLL_AT])
		self.assertEqual(self.sent, [])  # the shop sends no mail to the buyer, and nothing to the owner

	def test_the_same_order_is_never_dispatched_twice_by_a_second_runner_or_a_second_call(self):
		order = self.paid()
		handover.handover(order)

		self.assertEqual(handover.handover(order), "skipped")  # the claim of the hand-over
		made = package.build(order)
		again = automatic.AutomaticTransport()
		self.assertEqual(again.launch(made).code, "already_sent")  # the second guard, in the order itself
		self.assertEqual(len(self.client.named("dispatch")), 1)

	def test_five_runners_at_the_same_moment_send_one_dispatch(self):
		from fossdoc_shop.tests.hosting_case import run_threads

		order = self.paid()
		made = package.build(order)
		client = self.client
		frappe.db.commit()  # the other connections must see the order and hold no lock of this one

		def launch():
			return automatic.AutomaticTransport(client).launch(made).code

		results, errors = run_threads(frappe.local.site, [launch for _ in range(5)])

		self.assertEqual(errors, [])
		self.assertEqual(sorted(results), ["already_sent"] * 4 + ["dispatched"])
		self.assertEqual(len(client.named("dispatch")), 1)

	def test_a_bare_204_finds_the_run_by_its_name_with_a_few_tries(self):
		order = self.paid()
		self.client.script = {
			"dispatch": [(None, None)],
			"find_run": [None, None, (RUN, RUN_URL)],
		}

		handover.handover(order)

		self.assertEqual(
			self.client.named("find_run"),
			[f"deploy-tenant PRODUCTION deploy tsth-acme.fossdoc.com {order}"] * 3,
		)
		self.assertEqual(
			(self.run_row(order)[cart.RUN_ID], self.run_row(order)[cart.RUN_STATE]), (RUN, "queued")
		)

	def test_a_204_whose_run_is_not_found_is_followed_by_the_job_until_it_is_found(self):
		order = self.paid()
		self.client.script = {"dispatch": [(None, None)], "find_run": [None, None, None, (RUN, RUN_URL)]}

		handover.handover(order)

		row = self.run_row(order)
		self.assertEqual(
			(row[cart.STATE], row[cart.RUN_ID], row[cart.RUN_STATE]), ("started", None, "searching")
		)
		self.client.script["get_run"] = [("in_progress", "")]
		automatic.poll(self.later(1))
		row = self.run_row(order)
		self.assertEqual(
			(row[cart.RUN_ID], row[cart.RUN_URL], row[cart.RUN_STATE]), (RUN, RUN_URL, "in_progress")
		)
		self.assertEqual(len(self.client.named("dispatch")), 1)

	def test_what_the_host_would_refuse_is_not_sent_and_the_order_is_marked_for_the_owner(self):
		order = self.paid()
		made = package.build(order)
		bare = package.Package(**{**made.__dict__, "licence": b"<License><Info/></License>"})

		prepared = automatic.AutomaticTransport(self.client).prepare(bare)

		self.assertEqual((prepared.kind, prepared.code), (transport.UNKNOWN, "localization"))
		# through the hand-over: nothing goes out, the order is `unknown`, the owner is told and the note has no secret
		with patch.object(automatic, "licence_problem", lambda licence: "localization"):
			self.assertEqual(handover.handover(order), "unknown")
		self.assertEqual(self.client.calls, [])
		self.assertEqual(self.hosting_state(order), "unknown")
		self.assertEqual(frappe.db.get_value("Sales Order", order, cart.NOTE), "localization")
		(mail,) = self.sent
		self.assertEqual(mail["recipients"], ["owner-note@example.org"])

	def test_the_size_limit_and_a_missing_setting_stop_the_order_before_the_call(self):
		order = self.paid()
		big = package.build(order)
		big = package.Package(**{**big.__dict__, "licence": LICENCE.ljust(automatic.MAX_LICENCE + 1)})
		transport_ = automatic.AutomaticTransport(self.client)

		self.assertEqual(transport_.prepare(big).code, "licence_size")
		frappe.db.set_single_value("Hosting Settings", "order_public_key", "age1broken")
		self.assertEqual(transport_.prepare(package.build(order)).code, "not_configured")
		self.assertEqual(self.client.calls, [])

	def test_a_clear_refusal_is_tried_again_by_the_job_and_after_the_attempts_the_owner_is_told_once(self):
		order = self.paid()
		self.client.script = {"dispatch": [github.GitHubError(403), github.GitHubError(403)]}

		self.assertEqual(handover.handover(order), "released")  # the first attempt: nothing was started
		self.assertEqual(self.run_row(order)[cart.DISPATCHES], 0)
		self.assertEqual(self.sent, [])
		self.assertEqual(handover.handover(order), "failed")  # attempts used up

		self.assertEqual(self.hosting_state(order), "failed")
		self.assertEqual(frappe.db.get_value("Sales Order", order, cart.NOTE), "http_403")
		self.assertEqual(len(self.sent), 1)
		self.assertIn("http_403", self.sent[0]["message"])

	def test_an_answer_that_may_have_started_the_run_is_never_sent_again_and_the_job_finds_the_run(self):
		order = self.paid()
		self.client.script = {"dispatch": [github.GitHubError(502)], "find_run": [(RUN, RUN_URL)]}

		self.assertEqual(handover.handover(order), "unknown")

		row = self.run_row(order)
		self.assertEqual(
			(row[cart.STATE], row[cart.RUN_STATE], row[cart.DISPATCHES]), ("handed_over", "searching", 1)
		)
		self.assertEqual(handover.handover(order), "skipped")
		self.client.script["get_run"] = [("completed", "success")]
		automatic.poll(self.later(1))
		self.assertEqual(self.hosting_state(order), "done")
		self.assertEqual(len(self.client.named("dispatch")), 1)

	def test_when_the_switch_is_off_the_manual_path_is_unchanged_and_no_call_is_made(self):
		self.configure(transport="manual")
		order = self.paid()

		self.assertEqual(handover.handover(order), "handed_over")

		self.assertEqual(self.client.calls, [])
		self.assertFalse(self.run_row(order)[cart.RUN_STATE])
		self.assertEqual(len(package.build(order).commands()), 4)

	def test_the_choice_of_the_transport_needs_the_token_and_a_good_key_and_says_so_when_it_is_not_ready(
		self,
	):
		with patch.object(automatic, "client_factory", None), patch.object(automatic, "token", lambda: ""):
			chosen, fallback = transport.get_transport("automatic")
			self.assertEqual((chosen.name, fallback), ("manual", True))
		with patch.object(automatic, "client_factory", None), patch.object(automatic, "token", lambda: "t"):
			chosen, fallback = transport.get_transport("automatic")
			self.assertEqual((chosen.name, fallback), ("automatic", False))
		chosen, fallback = transport.get_transport("automatic")  # the fake client stands for the token
		self.assertEqual((chosen.name, fallback), ("automatic", False))


class TestFollow(AutomaticCase):
	def started(self, **script):
		order = self.paid()
		self.client.script = {key: list(value) for key, value in script.items()}
		handover.handover(order)
		return order

	def test_a_run_that_is_still_going_is_looked_at_again_and_its_state_follows(self):
		order = self.started(get_run=[("queued", ""), ("in_progress", "")])

		automatic.poll(self.later(1))
		self.assertEqual(self.run_row(order)[cart.RUN_STATE], "queued")
		automatic.poll(self.later(2))
		self.assertEqual(self.run_row(order)[cart.RUN_STATE], "in_progress")
		self.assertEqual(self.hosting_state(order), "started")
		self.assertEqual(self.client.named("delete_run"), [])

	def test_a_run_that_is_not_due_is_not_asked_and_one_that_is_due_is_taken_by_one_job_only(self):
		order = self.started(get_run=[("in_progress", "")])
		self.client.calls.clear()

		automatic.poll(state.now() - timedelta(minutes=5))  # before the time of the next look
		self.assertEqual(self.client.named("get_run"), [])

		at = self.later(1)
		automatic.poll(at)
		automatic.poll(at)  # the first look moved the time of the next one: the second job finds nothing due
		self.assertEqual(len(self.client.named("get_run")), 1)
		self.assertEqual(self.hosting_state(order), "started")

	def test_a_good_end_is_done_with_no_mail_from_the_shop_and_the_run_is_deleted_at_once(self):
		order = self.started(get_run=[("completed", "success")])

		result = automatic.poll(self.later(1))

		self.assertEqual(self.hosting_state(order), "done")
		self.assertEqual(self.client.named("delete_run"), [RUN])
		row = self.run_row(order)
		self.assertEqual(
			(row[cart.RUN_STATE], row[cart.POLL_AT], row[cart.DELETE_ATTEMPTS]), ("deleted", None, 1)
		)
		self.assertEqual(result["ended"], 1)
		self.assertEqual(self.sent, [])  # the host mails the buyer
		self.assertEqual(self.domain("tsth-acme")["status"], "tombstone")
		self.assertIsNone(
			desk.attention(frappe._dict({cart.STATE: "done", cart.RUN_STATE: "deleted"}), state.utcnow(), 24)
		)

	def test_a_bad_end_keeps_the_run_marks_the_order_and_tells_the_owner_without_secrets(self):
		order = self.started(get_run=[("completed", "failure")])

		automatic.poll(self.later(1))

		self.assertEqual(self.hosting_state(order), "failed")
		row = self.run_row(order)
		self.assertEqual(
			(row[cart.RUN_STATE], row[cart.RUN_URL], row[cart.NOTE], row[cart.POLL_AT]),
			("failure", RUN_URL, "run_failed", None),
		)
		self.assertEqual(self.client.named("delete_run"), [])  # kept for the diagnosis
		(mail,) = self.sent
		self.assertEqual(mail["recipients"], ["owner-note@example.org"])
		text = mail["subject"] + mail["message"]
		self.assertIn(RUN_URL, text)
		self.assertIn("tsth-acme.fossdoc.com", text)
		self.assertIn("h***@example.org", text)
		for secret in (ADMIN, "licence_b64", "<License", TOKEN, "BEGIN"):
			self.assertNotIn(secret, text)
		self.assertEqual(desk.attention(frappe._dict({cart.STATE: "failed"}), state.utcnow(), 24), "failed")
		automatic.poll(self.later(10))  # nothing follows a failed run by itself
		self.assertEqual(len(self.client.named("get_run")), 1)

	def test_a_run_without_an_end_in_thirty_minutes_is_for_the_owner_not_a_failure_and_is_kept(self):
		order = self.started(get_run=[("in_progress", "")] * 5)

		automatic.poll(self.later(10))
		self.assertEqual(self.hosting_state(order), "started")
		automatic.poll(self.later(31))

		self.assertEqual(self.hosting_state(order), "unknown")
		row = self.run_row(order)
		self.assertEqual((row[cart.RUN_STATE], row[cart.NOTE]), ("needs_review", "run_timeout"))
		self.assertEqual(self.client.named("delete_run"), [])
		self.assertEqual(len(self.sent), 1)
		self.assertEqual(self.client.named("dispatch").__len__(), 1)  # no automatic retry

	def test_errors_of_the_poll_are_waited_out_and_the_note_is_the_status_only(self):
		order = self.started(get_run=[github.GitHubError(403), github.GitHubError(0), github.GitHubError(0)])

		automatic.poll(self.later(1))
		automatic.poll(self.later(2))
		self.assertEqual(self.hosting_state(order), "started")
		automatic.poll(self.later(35))  # still no answer: after 30 minutes the owner is told
		self.assertEqual(self.hosting_state(order), "unknown")
		self.assertEqual(frappe.db.get_value("Sales Order", order, cart.NOTE), "no_answer")
		logs = json.dumps(frappe.get_all("Error Log", fields=["error", "method"]), default=str)
		self.assertNotIn(TOKEN, logs)

	def test_the_owner_sends_a_failed_order_again_with_the_same_order_ref_and_the_same_licence(self):
		order = self.started(get_run=[("completed", "failure")])
		automatic.poll(self.later(1))
		first = self.client.named("dispatch")[0]
		self.client.script = {"dispatch": [("5151", "https://github.com/x/y/actions/runs/5151")]}

		self.assertTrue(handover.requeue(order))
		self.assertEqual(self.hosting_state(order), "paid")
		self.assertEqual(self.run_row(order)[cart.RUN_ID], None)
		self.assertEqual(handover.handover(order), "started")

		second = self.client.named("dispatch")[1]
		self.assertEqual(
			(second["order_ref"], second["domain"], second["licence_file"]),
			(first["order_ref"], first["domain"], first["licence_file"]),
		)
		self.assertEqual(self.blob_of(second)["licence_b64"], self.blob_of(first)["licence_b64"])
		self.assertNotEqual(second["order"], first["order"])  # age is salted: the blob is made again
		row = self.run_row(order)
		self.assertEqual((row[cart.RUN_ID], row[cart.DISPATCHES]), ("5151", 2))


class TestDelete(AutomaticCase):
	def finished(self):
		order = self.paid()
		handover.handover(order)
		self.client.script = {"get_run": [("completed", "success")]}
		return order

	def test_a_delete_that_fails_is_tried_again_later_five_times_at_most_and_then_flagged_with_the_order_done(
		self,
	):
		order = self.finished()
		self.client.script["delete_run"] = [github.GitHubError(403)] * 5
		moments = []

		automatic.poll(self.later(1))
		for _ in range(6):
			row = self.run_row(order)
			if row[cart.POLL_AT] is None:
				break
			moments.append(row[cart.POLL_AT])
			automatic.poll(row[cart.POLL_AT] + timedelta(seconds=1))

		row = self.run_row(order)
		self.assertEqual(self.hosting_state(order), "done")
		self.assertEqual(
			(row[cart.RUN_STATE], row[cart.DELETE_ATTEMPTS], row[cart.POLL_AT]), ("delete_failed", 5, None)
		)
		self.assertEqual(len(self.client.named("delete_run")), 5)
		self.assertEqual(len(moments), 4)
		self.assertEqual(
			desk.attention(
				frappe._dict({cart.STATE: "done", cart.RUN_STATE: "delete_failed"}), state.utcnow(), 24
			),
			"run_not_deleted",
		)
		automatic.poll(self.later(60 * 24))  # nothing runs for ever
		self.assertEqual(len(self.client.named("delete_run")), 5)

	def test_a_delete_that_works_the_second_time_ends_the_follow_up(self):
		order = self.finished()
		self.client.script["delete_run"] = [github.GitHubError(502), None]

		automatic.poll(self.later(1))
		due = self.run_row(order)[cart.POLL_AT]
		automatic.poll(due + timedelta(seconds=1))

		row = self.run_row(order)
		self.assertEqual(
			(row[cart.RUN_STATE], row[cart.DELETE_ATTEMPTS], row[cart.POLL_AT]), ("deleted", 2, None)
		)

	def test_the_waits_are_inside_24_hours_and_there_are_five_tries(self):
		self.assertEqual(len(automatic.DELETE_DELAYS), 5)
		self.assertLess(sum(automatic.DELETE_DELAYS), 24 * 3600)


class TestUpdateOfALicence(AutomaticCase):
	"""The top-up is the next step; its code path is the same and must not resend an old licence."""

	def extension(self):
		first = self.make_order("tsth-first")
		second = self.make_order("tsth-ext")
		self.pay(second)
		frappe.db.set_value("Hosted Domain", "tsth-ext", "first_order", first)
		return second

	def test_an_update_has_the_action_and_no_address_and_is_never_sent_again(self):
		order = self.extension()
		made = package.build(order)
		sender = automatic.AutomaticTransport(self.client)

		self.assertEqual(sender.launch(made).code, "dispatched")
		(inputs,) = self.client.named("dispatch")
		self.assertEqual(inputs["action"], "update-licence")
		self.assertNotIn("admin_email", self.blob_of(inputs))
		self.assertEqual(automatic._action_of(order), "update-licence")
		# the run is forgotten (as after a failure) but the licence was sent once: it is never sent again
		automatic.put(order, {cart.RUN_ID: None, cart.RUN_STATE: None})
		self.assertEqual(sender.launch(made).code, "no_resend_update")
		frappe.db.set_value("Sales Order", order, cart.STATE, "failed")
		self.assertFalse(handover.requeue(order))
		self.assertEqual(len(self.client.named("dispatch")), 1)


class TestNothingLeaks(AutomaticCase):
	def test_the_token_is_read_from_the_password_field_and_is_in_no_dictionary_of_settings(self):
		doc = frappe.get_doc("Hosting Settings")
		doc.hosting_token = TOKEN
		doc.save()
		self.addCleanup(
			lambda: (
				frappe.db.set_single_value("Hosting Settings", "hosting_token", None),
				frappe.db.sql(
					"DELETE FROM `__Auth` WHERE doctype = 'Hosting Settings' AND fieldname = 'hosting_token'"
				),
				frappe.db.commit(),
			)
		)

		self.assertEqual(automatic.token(), TOKEN)
		self.assertNotIn(TOKEN, json.dumps(store.settings(), default=str))
		self.assertNotIn(
			TOKEN, frappe.db.get_single_value("Hosting Settings", "hosting_token") or ""
		)  # stored encrypted
		self.assertNotIn(TOKEN, json.dumps(desk.orders(), default=str))

	def test_after_a_whole_run_nothing_of_the_buyer_the_licence_or_the_blob_is_in_a_log_a_comment_or_a_note(
		self,
	):
		order = self.paid(admin_email=ADMIN)
		handover.handover(order)
		blob = self.client.named("dispatch")[0]["order"]
		self.client.script = {"get_run": [("completed", "failure")]}
		automatic.poll(self.later(1))

		written = {
			"Error Log": " ".join(
				str(r[0])
				for r in frappe.db.sql(
					"SELECT CONCAT(IFNULL(method,''), IFNULL(error,'')) FROM `tabError Log`"
				)
			),
			"Comment": " ".join(str(r[0]) for r in frappe.db.sql("SELECT content FROM `tabComment`")),
			"Version": " ".join(str(r[0]) for r in frappe.db.sql("SELECT data FROM `tabVersion`")),
			"note": str(frappe.db.get_value("Sales Order", order, cart.NOTE)),
			"fields": json.dumps(self.run_row(order), default=str),
			"mail": json.dumps(self.sent, default=str),
		}
		for name, text in written.items():
			for secret in (ADMIN, blob[:40], "licence_b64", TOKEN):
				self.assertNotIn(secret, text, name)


class TestSettingsOfTheAutomaticWay(FrappeTestCase):
	def tearDown(self):
		frappe.db.rollback()
		super().tearDown()

	def save(self, **values):
		doc = frappe.get_doc("Hosting Settings")
		doc.update(values)
		doc.save()

	def test_the_defaults_are_off_the_key_of_the_host_the_repository_the_workflow_and_the_failure_address(
		self,
	):
		meta = frappe.get_meta("Hosting Settings")

		self.assertEqual(meta.get_field("automatic_transport").default, "0")
		self.assertEqual(meta.get_field("hosting_token").fieldtype, "Password")
		self.assertEqual(
			(
				meta.get_field("order_public_key").default,
				meta.get_field("host_repository").default,
				meta.get_field("host_workflow").default,
				meta.get_field("failure_mail").default,
			),
			(
				"age1sja08mdd456fxrpvt7mp05r4rvp36lp0pp2hta3x5gz7ljnmdawqutc6l4",
				"tasmail/fossdoc-infra",
				"deploy-tenant.yml",
				"support@foss.ua",
			),
		)
		self.assertIsNone(meta.get_field("transport"))

	def test_a_wrong_key_repository_workflow_or_address_is_refused_when_it_is_saved(self):
		for field, value in (
			("order_public_key", "age1nonsense"),
			("host_repository", "no-slash"),
			("host_repository", "a/b/c"),
			("host_workflow", "../x.yml"),
			("host_workflow", "deploy-tenant"),
			("failure_mail", "not an address"),
		):
			with self.subTest(field=field, value=value), self.assertRaises(frappe.ValidationError):
				self.save(**{field: value})
				frappe.db.rollback()

	def test_a_saved_good_value_is_trimmed_and_read_back(self):
		self.save(
			host_repository=" tasmail/fossdoc-infra ", failure_mail=" a@example.org ", automatic_transport=1
		)

		config = store.settings()
		self.assertEqual(
			(config["host_repository"], config["failure_mail"], config["transport"]),
			("tasmail/fossdoc-infra", "a@example.org", "automatic"),
		)


class TestReviewNotes(FrappeTestCase):
	"""The two LOW notes of the review of the reserved names and the DNS check."""

	def test_the_lookup_asks_for_the_fqdn_with_a_trailing_dot_so_no_search_domain_can_answer(self):
		asked = []

		def resolver(name, port):
			asked.append(name)
			raise socket.gaierror(socket.EAI_NONAME, "no")

		with patch.object(socket, "getaddrinfo", resolver):
			self.assertEqual(namecheck.lookup("acme-docs.fossdoc.com"), namecheck.FREE)
			self.assertEqual(namecheck.lookup("acme-docs.fossdoc.com."), namecheck.FREE)

		self.assertEqual(asked, ["acme-docs.fossdoc.com.", "acme-docs.fossdoc.com."])

	def test_only_a_few_lookups_hang_at_once_and_the_next_one_says_unknown_without_a_thread(self):
		gate = threading.Event()
		started = threading.Semaphore(0)

		def hang(name, port):
			started.release()
			gate.wait(5)
			return [("x",)]

		with patch.object(socket, "getaddrinfo", hang), patch.object(namecheck, "TIMEOUT_SECONDS", 0.05):
			answers = [namecheck.lookup("a.fossdoc.com") for _ in range(namecheck.MAX_LOOKUPS)]
			self.assertEqual(set(answers), {namecheck.UNKNOWN})
			before = threading.active_count()
			self.assertEqual(
				namecheck.lookup("b.fossdoc.com"), namecheck.UNKNOWN
			)  # no free slot: refused to start
			self.assertEqual(threading.active_count(), before)
			gate.set()
			time.sleep(0.3)
		with patch.object(socket, "getaddrinfo", lambda *a: [("x",)]):
			self.assertEqual(namecheck.lookup("c.fossdoc.com"), namecheck.TAKEN)  # the slots came back

	def test_a_list_that_the_owner_cleared_stays_empty_even_when_the_stored_value_is_null(self):
		doc = frappe.get_doc("Hosting Settings")
		doc.reserved_names = "billing"
		doc.save()
		self.assertEqual(store.settings()["reserved_names"], ("billing",))

		frappe.db.sql(
			"UPDATE tabSingles SET value = NULL WHERE doctype = 'Hosting Settings' AND field = 'reserved_names'"
		)
		self.assertEqual(store.settings()["reserved_names"], ())  # NULL is a list that was cleared

		frappe.db.sql(
			"DELETE FROM tabSingles WHERE doctype = 'Hosting Settings' AND field = 'reserved_names'"
		)
		self.assertEqual(store.settings()["reserved_names"], ("forum", "site-qa"))  # never saved: the default
