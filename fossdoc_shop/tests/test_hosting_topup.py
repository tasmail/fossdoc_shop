"""M5b: several servers per customer, the page "Мої сервери", and a new licence (seats, term) of a server that exists.

No network: the host is the scripted client of test_hosting_automatic. What is proved here: only the servers of the
account of the session are ever shown or changed (the other account's name gets the answer of a name that does not
exist), the order of a new licence skips the name and the firm, one new licence is on its way at a time, the licence
goes through the same transport as a new server (action update-licence, no address), the server gets its seats and its
end only after the run succeeded, and the customer gets one short mail then.
"""

import base64
import json
from datetime import timedelta
from unittest.mock import patch

import frappe

from fossdoc_shop.hosting import api, automatic, cart, desk, handover, package, servers, status
from fossdoc_shop.tests.hosting_case import ADMIN, OTHER, RENTAL, HostedCase
from fossdoc_shop.tests.seed import seed_settings, use_language
from fossdoc_shop.tests.test_hosting_automatic import RUN, AutomaticCase


class TopupCase(HostedCase):
	def deployed(self, name="tsth-acme", account=ADMIN, seats=3, **fields):
		"""A server that is done (marked by the owner): its seats and its end are written."""
		order = self.make_order(name, account=account, items=((RENTAL, seats),), **fields)
		self.pay(order)
		handover.handover(order)
		handover.mark(order, "done")
		frappe.db.commit()
		return order

	def topup(self, name="tsth-acme", seats=2, account=ADMIN, kind="seats", **fields):
		"""The order of the cart that is a payment for the server `name`: `seats` ADDED seats (kind seats), or a renewal (kind
		renew: the line is the seats the server has now, whatever `seats` says)."""
		fields.setdefault("hosting_action", cart.UPDATE_LICENCE)
		fields.setdefault("hosting_kind", kind)
		if kind == "renew":
			seats = int(frappe.db.get_value("Hosted Domain", name, "seats") or 3)
		return self.make_order(name, account=account, items=((RENTAL, seats),), reserve=False, **fields)

	def server(self, name="tsth-acme"):
		return frappe.db.get_value(
			"Hosted Domain",
			name,
			["seats", "valid_until", "paid_until", "topup_order", "status", "first_order"],
			as_dict=True,
		)


class TestServersOfAnAccount(TopupCase):
	def test_a_customer_may_own_several_servers_each_with_its_own_seats_and_end(self):
		self.deployed("tsth-one", seats=3)
		self.deployed("tsth-two", seats=7)

		rows = {row["subdomain"]: row for row in servers.rows_of(ADMIN)}

		self.assertEqual(sorted(rows), ["tsth-one", "tsth-two"])
		self.assertEqual((rows["tsth-one"]["seats"], rows["tsth-two"]["seats"]), (3, 7))
		for row in rows.values():
			self.assertEqual((row["state"], row["can_change"]), ("active", True))
			self.assertIsNotNone(row["paid_until"])
			self.assertEqual(row["address"], f"https://{row['subdomain']}.fossdoc.com")

	def test_a_server_that_is_not_done_is_creating_and_cannot_be_changed(self):
		order = self.make_order("tsth-new")
		self.pay(order)
		handover.handover(order)

		(row,) = servers.rows_of(ADMIN)

		self.assertEqual((row["state"], row["can_change"]), ("creating", False))

	def test_a_suspended_server_can_be_changed_and_a_removed_one_cannot(self):
		order = self.deployed("tsth-acme")
		handover.set_instance(order, "suspended")
		self.assertEqual(
			[(r["state"], r["can_change"]) for r in servers.rows_of(ADMIN)], [("suspended", True)]
		)
		handover.set_instance(order, "removed")
		self.assertEqual(
			[(r["state"], r["can_change"]) for r in servers.rows_of(ADMIN)], [("removed", False)]
		)

	def test_another_account_sees_nothing_of_it_and_owned_says_none(self):
		self.deployed("tsth-acme")

		self.assertEqual(servers.rows_of(OTHER), [])
		self.assertEqual(servers.rows_of(""), [])
		self.assertIsNone(servers.owned("tsth-acme", OTHER))
		self.assertIsNone(servers.owned("tsth-acme", ""))
		self.assertIsNone(servers.owned("", ADMIN))
		self.assertIsNone(servers.owned("tsth-none", ADMIN))
		self.assertIsNotNone(servers.owned("tsth-acme", ADMIN))

	def test_a_name_that_is_only_reserved_is_not_a_server(self):
		self.reserve("tsth-held", ADMIN)

		self.assertEqual(servers.rows_of(ADMIN), [])
		self.assertIsNone(servers.owned("tsth-held", ADMIN))


class TestAccountsAreCompared(TopupCase):
	def test_the_account_is_compared_the_same_way_in_the_list_and_in_the_check_whatever_the_case(self):
		self.deployed("tsth-acme")
		frappe.db.set_value("Hosted Domain", "tsth-acme", "account", ADMIN.upper())
		frappe.db.commit()

		self.assertEqual([r["subdomain"] for r in servers.rows_of(ADMIN)], ["tsth-acme"])
		self.assertEqual([r["subdomain"] for r in servers.rows_of(f"  {ADMIN}  ")], ["tsth-acme"])
		self.assertIsNotNone(servers.owned("tsth-acme", ADMIN))
		self.assertIsNotNone(servers.owned("tsth-acme", ADMIN.upper()))
		frappe.db.set_value("Hosted Domain", "tsth-acme", "account", ADMIN)
		frappe.db.commit()
		self.assertEqual([r["subdomain"] for r in servers.rows_of(ADMIN.upper())], ["tsth-acme"])
		self.assertIsNotNone(servers.owned("tsth-acme", ADMIN.upper()))
		self.assertIsNone(servers.owned("tsth-acme", OTHER.upper()))
		self.assertEqual(servers.rows_of(OTHER.upper()), [])


class TestBackfill(TopupCase):
	def test_servers_from_before_get_their_seats_and_end_once_and_the_list_then_reads_no_file(self):
		self.deployed("tsth-old", seats=6)
		frappe.db.set_value("Hosted Domain", "tsth-old", {"seats": 0, "valid_until": None})
		frappe.db.commit()

		from fossdoc_shop.patches import backfill_server_seats

		backfill_server_seats.execute()

		row = self.server("tsth-old")
		self.assertEqual(row["seats"], 6)
		self.assertIsNotNone(row["paid_until"])
		with (
			patch.object(status, "valid_until", side_effect=AssertionError("a licence file was read")),
			patch.object(servers, "seats_of", side_effect=AssertionError("an order was summed")),
		):
			(listed,) = servers.rows_of(ADMIN)
		self.assertEqual(listed["seats"], 6)
		self.assertEqual(servers.backfill(), 0)  # a second run changes nothing


class TestTheEndpoints(TopupCase):
	def setUp(self):
		super().setUp()
		self.turn_on = self.configure(enabled=1)

	def test_a_guest_has_nothing_and_the_methods_are_not_open_to_guests(self):
		frappe.set_user("Guest")
		for call in (lambda: api.my_servers(), lambda: api.save_cart_topup("tsth-acme")):
			with self.assertRaises(frappe.PermissionError):
				call()
		for method in (api.my_servers, api.save_cart_topup):
			self.assertNotIn(method, frappe.guest_methods)
			self.assertIn(method, frappe.whitelisted)

	def test_the_list_is_the_one_of_the_session_account_and_nothing_in_the_request_changes_that(self):
		self.deployed("tsth-acme")
		self.deployed("tsth-theirs", account=OTHER)

		frappe.set_user(ADMIN)
		mine = api.my_servers()
		frappe.set_user(OTHER)
		theirs = api.my_servers()

		self.assertEqual([r["subdomain"] for r in mine["servers"]], ["tsth-acme"])
		self.assertEqual([r["subdomain"] for r in theirs["servers"]], ["tsth-theirs"])
		self.assertTrue(mine["enabled"])
		self.assertNotIn("tsth-theirs", json.dumps(mine, default=str))
		self.assertNotIn(ADMIN, json.dumps(theirs, default=str))

	def test_another_accounts_server_is_refused_with_the_answer_for_a_name_that_does_not_exist(self):
		self.deployed("tsth-theirs", account=OTHER)
		frappe.set_user(ADMIN)

		messages = []
		for name in ("tsth-theirs", "tsth-nothing", "", "../x", "tsth-theirs\n"):
			with (
				self.assertRaises(frappe.ValidationError) as caught,
				patch.object(api.cart, "open_cart_quotation", return_value="QTN-X"),
				patch.object(api.cart, "quotation_has_rental", return_value=True),
			):
				api.save_cart_topup(name)
			messages.append(str(caught.exception))

		self.assertEqual(len(set(messages)), 1)
		self.assertNotIn("tsth-theirs", messages[0])

	def test_the_cart_becomes_a_new_licence_of_the_server_with_its_firm_and_the_customers_address(self):
		self.deployed("tsth-acme", org_name="Firma One")
		frappe.set_user(ADMIN)
		written = {}
		real = frappe.db.set_value

		def capture(doctype, name, values=None, *args, **kwargs):
			if doctype == "Quotation":
				written.update(values)
				return None
			return real(doctype, name, values, *args, **kwargs)

		with (
			patch.object(api.cart, "open_cart_quotation", return_value="QTN-X"),
			patch.object(api.cart, "quotation_has_rental", return_value=True),
			patch.object(api.cart, "quotation_codes", return_value=[RENTAL]),
			patch.object(api.cart, "quotation_rental_qty", return_value=3),
			patch.object(frappe.db, "set_value", capture),
		):
			answer = api.save_cart_topup("tsth-acme")

		self.assertTrue(answer["cart"])
		self.assertEqual((answer["kind"], answer["line"]), ("renew", {"item_code": RENTAL, "qty": 3}))
		self.assertEqual(written[cart.ACTION], "update-licence")
		self.assertEqual(written[cart.KIND], "renew")
		self.assertEqual((written[cart.SUBDOMAIN], written[cart.ORG_NAME]), ("tsth-acme", "Acme"))
		self.assertEqual(written[cart.ADMIN_EMAIL], ADMIN)

	def test_without_a_rental_line_in_the_cart_the_customer_is_sent_on_to_the_calculator(self):
		self.deployed("tsth-acme")
		frappe.set_user(ADMIN)

		with patch.object(api.cart, "open_cart_quotation", return_value=None):
			answer = api.save_cart_topup("tsth-acme")

		self.assertFalse(answer["cart"])
		self.assertEqual(
			answer["line"], {"item_code": RENTAL, "qty": 3}
		)  # the server says the line, the front adds it

	def test_a_server_that_cannot_be_changed_is_refused_with_words_for_the_customer(self):
		use_language(self, "uk")
		order = self.make_order("tsth-new")
		self.pay(order)
		handover.handover(order)
		frappe.set_user(ADMIN)

		with self.assertRaises(frappe.ValidationError) as caught:
			api.save_cart_topup("tsth-new")

		self.assertIn("створюється", str(caught.exception))

	def test_a_new_name_after_a_top_up_makes_the_cart_a_new_server_again(self):
		frappe.set_user(ADMIN)
		quotation = {}
		real = frappe.db.set_value

		def capture(doctype, name, values=None, *args, **kwargs):
			if doctype == "Quotation":
				quotation.update(values)
				return None
			return real(doctype, name, values, *args, **kwargs)

		with (
			patch.object(api.cart, "open_cart_quotation", return_value="QTN-X"),
			patch.object(api.cart, "quotation_has_rental", return_value=True),
			patch.object(api.cart, "quotation_rental_qty", return_value=3),
			patch.object(frappe.db, "set_value", capture),
		):
			api.save_cart_fields("tsth-fresh", "Acme")

		self.assertEqual(quotation[cart.ACTION], "deploy")


class TestTheOrder(TopupCase):
	def test_the_order_of_a_new_licence_needs_no_name_and_takes_the_firm_of_the_server(self):
		self.deployed("tsth-acme", org_name="Firma One")

		order = self.topup(org_name="Typed Again")

		row = self.row(order, cart.ORG_NAME, cart.SUBDOMAIN, cart.ACTION, cart.ADMIN_EMAIL)
		self.assertEqual(row[cart.ORG_NAME], "Acme")  # the firm of the server, not what the order carried
		self.assertEqual(
			(row[cart.SUBDOMAIN], row[cart.ACTION], row[cart.ADMIN_EMAIL]),
			("tsth-acme", "update-licence", ADMIN),
		)

	def test_the_server_of_another_account_cannot_be_ordered(self):
		self.deployed("tsth-theirs", account=OTHER)

		with self.assertRaises(frappe.ValidationError):
			self.topup("tsth-theirs", account=ADMIN)

	def test_a_name_that_is_not_a_server_a_reserved_name_and_a_server_in_the_making_are_refused(self):
		self.reserve("tsth-held", ADMIN)
		making = self.make_order("tsth-making")
		self.pay(making)
		for name in ("tsth-none", "tsth-held", "tsth-making"):
			with self.subTest(name), self.assertRaises(frappe.ValidationError):
				self.topup(name)

	def test_a_removed_server_is_refused(self):
		order = self.deployed("tsth-acme")
		handover.set_instance(order, "removed")

		with self.assertRaises(frappe.ValidationError):
			self.topup()

	def test_a_second_new_licence_is_refused_while_one_is_on_its_way(self):
		use_language(self, "uk")
		self.deployed("tsth-acme")
		first = self.topup()
		self.pay(first)
		self.assertEqual(self.server()["topup_order"], first)

		with self.assertRaises(frappe.ValidationError) as caught:
			self.topup(seats=9)

		self.assertIn("оплачено", str(caught.exception))

	def test_a_new_server_order_is_checked_as_before(self):
		order = self.make_order("tsth-fresh2")  # no action: the name step as before

		self.assertEqual(self.row(order, cart.SUBDOMAIN)[cart.SUBDOMAIN], "tsth-fresh2")
		with self.assertRaises(frappe.ValidationError):
			self.make_order("tsth-nope", reserve=False)  # a name that is not reserved for the account


class TestSendAgain(TopupCase):
	"""Review: the owner's "again" of a new licence that was never sent must pass what the payment passed."""

	def blocked_by_another(self):
		self.deployed("tsth-acme")
		first = self.topup(seats=2)
		second = self.topup(seats=6)  # both were made before either was paid
		self.pay(first)
		self.pay(second, name="PAY-2")
		frappe.db.set_value("Sales Order", second, {cart.STATE: "failed", cart.NOTE: "x"})
		frappe.db.commit()
		return first, second

	def test_a_licence_is_not_sent_again_while_an_earlier_payment_of_the_server_is_not_finished(self):
		use_language(self, "en")
		first, second = self.blocked_by_another()

		self.assertFalse(handover.requeue(second))
		self.assertEqual(handover.requeue_problem(second), "earlier")
		self.assertEqual(self.hosting_state(second), "failed")
		self.assertEqual(self.server()["topup_order"], first)  # the place was not taken from the first
		frappe.set_user("Administrator")
		with self.assertRaises(frappe.ValidationError) as caught:
			desk.requeue(second)
		self.assertIn("earlier payment", str(caught.exception))

	def test_when_the_earlier_one_is_done_the_same_order_goes_out_and_holds_the_place(self):
		first, second = self.blocked_by_another()
		frappe.db.set_value("Sales Order", first, cart.STATE, "done")
		servers.release_topup(first)
		frappe.db.commit()

		self.assertTrue(handover.requeue(second))

		self.assertEqual(self.hosting_state(second), "paid")
		self.assertEqual(self.server()["topup_order"], second)

	def test_a_licence_for_a_server_that_is_gone_is_not_sent(self):
		order = self.deployed("tsth-acme")
		new = self.topup()
		self.pay(new)
		handover.set_instance(order, "removed")
		frappe.db.set_value("Sales Order", new, {cart.STATE: "failed", cart.NOTE: "x"})
		servers.release_topup(new)
		frappe.db.set_value("Hosted Domain", "tsth-acme", "topup_order", None)
		frappe.db.commit()

		self.assertFalse(handover.requeue(new))
		self.assertEqual(handover.requeue_problem(new), "server_state")
		self.assertIsNone(self.server()["topup_order"])
		frappe.set_user("Administrator")
		with self.assertRaises(frappe.ValidationError):
			desk.requeue(new)

	def test_a_licence_of_another_account_is_not_sent_and_a_new_server_is_as_before(self):
		self.deployed("tsth-acme")
		new = self.topup()
		frappe.db.set_value("Sales Order", new, {cart.STATE: "failed", "contact_email": OTHER})
		frappe.db.commit()
		self.assertEqual(handover.requeue_problem(new), "server_state")

		fresh = self.make_order("tsth-fresh3")
		self.pay(fresh)
		handover.handover(fresh)
		handover.mark(fresh, "failed", "x")
		self.assertIsNone(handover.requeue_problem(fresh))
		self.assertTrue(handover.requeue(fresh))

	def test_a_check_that_finds_the_order_not_failed_claims_nothing(self):
		self.deployed("tsth-acme")
		order = self.topup()
		frappe.db.commit()

		self.assertFalse(handover.requeue(order))  # not failed and not unknown
		self.assertIsNone(self.server()["topup_order"])

	def test_a_licence_that_was_never_sent_and_failed_for_its_own_reason_goes_out_again_and_keeps_its_place(
		self,
	):
		self.deployed("tsth-acme")
		order = self.topup()
		self.pay(order)
		frappe.db.set_value("Sales Order", order, {cart.STATE: "failed", cart.NOTE: "http_403"})
		frappe.db.commit()

		self.assertTrue(handover.requeue(order))
		self.assertEqual(self.server()["topup_order"], order)


class TestThePayment(TopupCase):
	def test_a_paid_new_licence_takes_no_name_and_claims_the_servers_one_place(self):
		self.deployed("tsth-acme")
		before = self.domain("tsth-acme")
		order = self.topup(seats=2)

		self.pay(order)

		self.assertEqual(self.hosting_state(order), "paid")
		self.assertEqual(
			self.domain("tsth-acme"), before
		)  # the name, its status and its first order are untouched
		self.assertEqual(self.server()["topup_order"], order)
		self.assertTrue(self.jobs("handover.handover"))

	def test_two_payments_made_before_either_was_paid_are_both_taken_and_the_second_waits_for_the_first(self):
		self.deployed("tsth-acme")
		first = self.topup(seats=5)
		second = self.topup(seats=6)
		self.pay(first)

		self.pay(second, name="PAY-2")

		self.assertEqual(self.hosting_state(first), "paid")
		self.assertEqual(self.hosting_state(second), "paid")  # not failed: it goes after the first
		self.assertEqual(self.server()["topup_order"], first)
		self.assertEqual(servers.earlier_unfinished(second), first)
		self.assertIsNone(servers.earlier_unfinished(first))

	def test_a_server_that_was_removed_after_the_order_is_for_the_owner(self):
		order = self.deployed("tsth-acme")
		new = self.topup()
		handover.set_instance(order, "removed")

		self.pay(new)

		self.assertEqual(self.hosting_state(new), "failed")
		self.assertEqual(frappe.db.get_value("Sales Order", new, cart.NOTE), "server_state")
		self.assertIsNone(self.server()["topup_order"])

	def test_the_licence_has_the_new_seats_the_firm_of_the_server_and_the_language(self):
		self.deployed("tsth-acme", org_name="Firma One")
		order = self.topup(seats=2)
		self.pay(order)

		made = package.build(order)

		self.assertEqual((made.action, made.extension), ("update-licence", True))
		self.assertEqual((made.init_name, made.init), (None, None))  # no init file for a live tenant
		self.assertEqual(made.department, "Acme")
		self.assertIn(b"<MaxUserAccounts>5</MaxUserAccounts>", made.licence)
		self.assertEqual(automatic.licence_problem(made.licence), None)
		self.assertEqual(made.inputs()["action"], "update-licence")
		self.assertIn("-f action=update-licence", made.workflow_command())
		self.assertEqual(servers.seats_of(order), 2)  # the line is the added seats
		self.assertEqual(
			frappe.db.get_value("Sales Order", order, cart.SEATS_AFTER), 5
		)  # the server has five then

	def test_the_payment_letter_and_the_order_page_say_the_licence_is_being_updated(self):
		use_language(self, "uk")
		from fossdoc_shop import payment

		self.deployed("tsth-acme")
		order = self.topup()
		self.pay(order)

		info = payment.payment_order(
			frappe._dict(reference_doctype="Sales Order", reference_name=order, get=lambda *a: None)
		)
		doc = frappe.get_doc("Sales Order", order)
		block = status.block(doc)

		self.assertTrue(info["hosting_update"])
		self.assertEqual(block["kind"], "updating")
		self.assertIn("оновлюємо", block["text"])


class TestTheRunOfANewLicence(AutomaticCase):
	def deployed(self):
		order = self.make_order("tsth-acme", items=((RENTAL, 3),))
		self.pay(order)
		handover.handover(order)  # the transport is automatic: the order is sent
		self.client.script = {"get_run": [("completed", "success")]}
		automatic.poll(self.later(1))
		self.client.calls.clear()
		self.client.script = {}
		self.sent.clear()
		self.assertEqual(self.hosting_state(order), "done")
		return order

	def topup(self, seats=2):
		order = self.make_order(
			"tsth-acme",
			items=((RENTAL, seats),),
			reserve=False,
			hosting_action=cart.UPDATE_LICENCE,
			hosting_kind="seats",
		)
		self.pay(order)
		return order

	def server(self):
		return frappe.db.get_value(
			"Hosted Domain", "tsth-acme", ["seats", "valid_until", "topup_order"], as_dict=True
		)

	def test_the_same_transport_sends_update_licence_without_an_address_and_waits_for_the_run(self):
		self.deployed()
		order = self.topup(seats=2)

		self.assertEqual(handover.handover(order), "started")

		(inputs,) = self.client.named("dispatch")
		self.assertEqual(
			(inputs["action"], inputs["order_ref"], inputs["licence_file"]),
			("update-licence", order, f"{order}.xml"),
		)
		blob = self.blob_of(inputs)
		self.assertEqual(sorted(blob), ["domain", "licence_b64", "licence_name", "order", "v"])
		self.assertEqual((blob["order"], blob["domain"]), (order, "tsth-acme.fossdoc.com"))
		self.assertIn(b"<MaxUserAccounts>5</MaxUserAccounts>", base64.b64decode(blob["licence_b64"]))
		self.assertEqual(
			self.server()["seats"], 3
		)  # nothing is written to the server before the run succeeded
		self.assertEqual(self.sent, [])

	def test_two_payments_of_one_server_never_run_at_the_host_at_once_the_second_goes_after_the_first_ends(
		self,
	):
		self.deployed()

		def made(seats):
			return self.make_order(
				"tsth-acme",
				items=((RENTAL, seats),),
				reserve=False,
				hosting_action=cart.UPDATE_LICENCE,
				hosting_kind="seats",
			)

		first, second = made(2), made(3)
		self.pay(first)
		self.pay(second, name="PAY-2")

		self.assertEqual(handover.handover(first), "started")
		self.assertEqual(handover.handover(second), "waiting")  # the first is at the host
		self.assertEqual(len(self.client.named("dispatch")), 1)
		self.client.script = {"get_run": [("completed", "success")], "delete_run": [None]}
		self.enqueued.clear()
		automatic.poll(self.later(1))
		self.assertEqual([kw["order"] for kw in self.jobs("handover.handover")], [second])
		self.assertEqual(handover.handover(second), "started")
		self.assertEqual(len(self.client.named("dispatch")), 2)

	def test_after_the_success_the_server_has_its_new_seats_and_end_and_the_customer_one_short_mail(self):
		self.deployed()
		old_end = self.server()["valid_until"]
		order = self.topup(seats=2)
		handover.handover(order)
		self.client.script = {"get_run": [("completed", "success")], "delete_run": [None]}

		automatic.poll(self.later(1))

		self.assertEqual(self.hosting_state(order), "done")
		row = self.server()
		self.assertEqual(row["seats"], 5)
		self.assertGreater(row["valid_until"], old_end - timedelta(seconds=1))
		self.assertIsNone(row["topup_order"])  # one new licence at a time: this one is finished
		self.assertEqual(self.client.named("delete_run"), [RUN])
		# the job of the mail is queued after the commit, once; running it sends the one mail
		(job,) = self.jobs("topup_mail.deliver")
		self.assertTrue(job["enqueue_after_commit"])
		from fossdoc_shop.hosting import topup_mail

		self.assertEqual(topup_mail.deliver(order), "sent")
		(mail,) = self.sent
		self.assertEqual(mail["recipients"], [ADMIN])
		text = frappe.utils.strip_html_tags(mail["message"])
		self.assertIn("https://tsth-acme.fossdoc.com", text)
		self.assertIn("5", text)

	def test_a_failed_run_changes_nothing_on_the_server_sends_no_mail_to_the_customer_and_keeps_the_place(
		self,
	):
		self.deployed()
		order = self.topup(seats=2)
		handover.handover(order)
		self.client.script = {"get_run": [("completed", "failure")]}

		automatic.poll(self.later(1))

		self.assertEqual(self.hosting_state(order), "failed")
		row = self.server()
		self.assertEqual((row["seats"], row["topup_order"]), (3, order))
		self.assertEqual(
			[m["recipients"] for m in self.sent], [["owner-note@example.org"]]
		)  # the owner, not the customer
		self.assertEqual(self.jobs("topup_mail.deliver"), [])
		self.assertFalse(handover.requeue(order))  # a licence that was sent is never sent again
		self.assertEqual(len(self.client.named("dispatch")), 1)
		# the owner gives it up: the place is free for the customer's next order
		self.assertTrue(handover.mark(order, "refused", "gave up"))
		self.assertIsNone(self.server()["topup_order"])

	def test_the_mail_is_sent_only_for_a_done_new_licence_and_in_the_language_of_the_order(self):
		from fossdoc_shop.hosting import topup_mail

		self.deployed()
		order = self.topup(seats=2)
		self.assertEqual(topup_mail.deliver(order), "skipped")  # not done
		handover.handover(order)
		self.client.script = {"get_run": [("completed", "success")]}
		automatic.poll(self.later(1))
		subjects = {}
		for lang in ("uk", "ru", "en"):
			frappe.db.set_value("Sales Order", order, "language", lang)
			self.sent.clear()
			self.assertEqual(topup_mail.deliver(order), "sent")
			subjects[lang] = self.sent[0]["subject"]
			text = frappe.utils.strip_html_tags(self.sent[0]["message"]).lower()
			for word in ("xml", "licence file", "token", "api", "github", "docker", ".json", "order_ref"):
				self.assertNotIn(word, text, (lang, word))
			self.assertNotIn("<license", self.sent[0]["message"].lower())
		self.assertEqual(
			subjects,
			{
				"uk": "Ліцензію вашого сервера FossDoc оновлено",
				"ru": "Лицензия вашего сервера FossDoc обновлена",
				"en": "The licence of your FossDoc server is updated",
			},
		)
		# a deploy order never gets this mail
		first = frappe.db.get_value("Hosted Domain", "tsth-acme", "first_order")
		self.assertEqual(topup_mail.deliver(first), "skipped")

	def test_the_manual_fallback_installs_the_same_way_when_the_owner_marks_done(self):
		self.configure(transport="manual")
		first = self.make_order("tsth-man", items=((RENTAL, 3),))
		self.pay(first)
		handover.handover(first)
		handover.mark(first, "done")
		order = self.make_order(
			"tsth-man",
			items=((RENTAL, 8),),
			reserve=False,
			hosting_action=cart.UPDATE_LICENCE,
			hosting_kind="seats",
		)
		self.pay(order)

		self.assertEqual(handover.handover(order), "handed_over")
		made = package.build(order)
		self.assertEqual(made.action, "update-licence")
		self.assertEqual(len(desk.get_package(order)["names"]), 1)
		self.assertEqual(frappe.db.get_value("Hosted Domain", "tsth-man", "seats"), 3)
		self.assertTrue(handover.mark(order, "done"))

		self.assertEqual(
			frappe.db.get_value("Hosted Domain", "tsth-man", "seats"), 11
		)  # three and eight added
		self.assertEqual(len(self.jobs("topup_mail.deliver")), 1)


class TestThePage(TopupCase):
	def context(self, user):
		from fossdoc_shop.templates.pages import my_servers

		frappe.set_user(user)
		return my_servers.get_context(frappe._dict())

	def test_a_guest_is_sent_to_the_login_page_and_sees_nothing(self):
		with self.assertRaises(frappe.Redirect):
			self.context("Guest")
		self.assertIn("/login", frappe.local.flags.redirect_location)

	def test_the_page_lists_the_servers_of_the_logged_in_customer_with_the_words_for_each_state(self):
		use_language(self, "uk")
		self.configure(enabled=1)
		seed_settings()  # the address of the calculator
		self.deployed("tsth-acme", seats=4)
		making = self.make_order("tsth-new")
		self.pay(making)
		self.deployed("tsth-theirs", account=OTHER)

		context = self.context(ADMIN)

		rows = {row["subdomain"]: row for row in context.servers}
		self.assertEqual(sorted(rows), ["tsth-acme", "tsth-new"])
		self.assertEqual(
			(rows["tsth-acme"]["seats"], rows["tsth-acme"]["state_text"], rows["tsth-acme"]["can_change"]),
			(4, "Працює", True),
		)
		self.assertEqual(
			(rows["tsth-new"]["state_text"], rows["tsth-new"]["can_change"]), ("Створюється", False)
		)
		self.assertNotIn("tsth-theirs", json.dumps(context.servers, default=str))
		self.assertTrue(context.calculator_url.endswith("/calc"))
		other = self.context(OTHER)
		self.assertEqual([r["subdomain"] for r in other.servers], ["tsth-theirs"])

	def test_the_page_is_empty_while_the_hosting_is_switched_off(self):
		self.configure(enabled=0)
		self.deployed("tsth-acme")

		self.assertEqual(self.context(ADMIN).servers, [])

	def test_the_page_has_the_two_buttons_and_every_text_is_translated(self):
		import csv
		from pathlib import Path

		root = Path(frappe.get_app_path("fossdoc_shop"))
		html = (root / "templates" / "pages" / "my_servers.html").read_text(encoding="utf-8")
		texts = [
			"Мої сервери",
			"Продовжити на місяць",
			"Додати місця",
			"Оплачено до",
			"Історія оплат",
			"Додати ще один сервер",
			"У вас ще немає серверів.",
			"Створюється",
			"Оновлюється",
		]
		for lang in ("ru", "en"):
			rows = {
				r[0]: r[1]
				for r in csv.reader((root / "translations" / f"{lang}.csv").open(encoding="utf-8"))
				if len(r) > 1
			}
			for text in texts:
				self.assertIn(
					text,
					html
					if text not in ("Створюється", "Оновлюється")
					else (root / "templates" / "pages" / "my_servers.py").read_text(encoding="utf-8"),
				)
				self.assertIn(text, rows, (lang, text))
		self.assertIn("save_cart_topup", html)
		self.assertIn("?server=new", html)
		self.assertIn(
			{"from_route": "/my-servers", "to_route": "my_servers"},
			__import__("fossdoc_shop.hooks", fromlist=["x"]).website_route_rules,
		)
		for word in ("workflow", "token", "xml", "ssh"):
			self.assertNotIn(
				word, html.lower().split("<script>")[0]
			)  # the words of the page hold no technical detail
		use_language(self, "en")
