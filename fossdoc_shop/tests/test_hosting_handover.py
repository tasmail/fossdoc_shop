"""The hand-over of a paid server (plan M4): the hook, the guarded claim, the Manual transport, the owner's marks, the
name after the payment, the retry job and the order in which results apply. Run with the dev bench."""

import json
from datetime import timedelta
from unittest.mock import patch

import frappe

from fossdoc_shop.hosting import api, cart, handover, package, state, transport
from fossdoc_shop.tests.hosting_case import ADMIN, OTHER, RENTAL, HostedCase, run_threads
from fossdoc_shop.tests.hosting_fakes import FakeTransport


class TestOnPaid(HostedCase):
	def test_the_hook_moves_the_order_to_paid_orders_the_name_and_queues_the_job_after_the_commit(self):
		order = self.make_order()

		self.pay(order)

		self.assertEqual(self.hosting_state(order), "paid")
		self.assertEqual(self.domain("tsth-acme"), {"status": "ordered", "first_order": order})
		(job,) = self.jobs("handover.handover")
		self.assertTrue(job["enqueue_after_commit"])  # never inside the payment callback
		self.assertEqual(job["order"], order)
		self.assertIsNotNone(frappe.db.get_value("Sales Order", order, cart.PAID_AT))

	def test_the_transport_is_not_run_by_the_hook(self):
		order = self.make_order()
		fake = FakeTransport()
		transport.REGISTRY["fake"] = lambda: fake
		self.addCleanup(transport.REGISTRY.pop, "fake")
		self.configure(transport="fake")

		self.pay(order)

		self.assertEqual(fake.calls, [])

	def test_the_payment_time_is_kept_for_the_licence(self):
		order = self.make_order()
		paid_at = state.utcnow() - timedelta(days=3, seconds=17)

		self.pay(order, paid_at=paid_at)

		self.assertEqual(frappe.db.get_value("Sales Order", order, cart.PAID_AT), paid_at)

	def test_a_second_payment_of_the_order_is_booked_with_a_note_and_changes_nothing_else(self):
		order = self.make_order()
		self.pay(order, "PAY-1")
		handover.handover(order)
		before = self.row(order, cart.STATE, cart.ATTEMPT, cart.PAID_AT)

		self.pay(order, "PAY-2")

		self.assertEqual(self.row(order, cart.STATE, cart.ATTEMPT, cart.PAID_AT), before)
		self.assertEqual(len(self.jobs("handover.handover")), 1)
		notes = frappe.get_all(
			"Comment", filters={"reference_doctype": "Sales Order", "reference_name": order}, pluck="content"
		)
		self.assertTrue(any("Second payment booked (PAY-2)" in note for note in notes))

	def test_a_payment_of_something_else_or_of_an_old_order_does_nothing(self):
		purchase = self.make_order("tsth-buy", items=(("FD-SEAT", 2),))
		old = self.make_order("tsth-old", reserve=False, order_type="Sales", **{cart.SUBDOMAIN: None})
		handover.on_paid(frappe._dict(reference_doctype="Quotation", reference_name=purchase))
		self.pay(purchase)
		self.pay(old)

		self.assertEqual(self.hosting_state(purchase) or "", "")
		self.assertEqual(self.hosting_state(old) or "", "")
		self.assertEqual(self.jobs("handover.handover"), [])

	def test_an_error_inside_the_hook_never_reaches_the_payment_and_logs_no_address(self):
		order = self.make_order()
		with unittest_patch(handover, "_on_paid", RuntimeError(f"boom {ADMIN}")):
			self.pay(order)  # no exception

		logs = frappe.get_all("Error Log", filters={"method": ["like", "%hand-over%"]}, fields=["error"])
		self.assertTrue(logs)
		self.assertNotIn(ADMIN, json.dumps(logs, default=str))

	def test_an_expired_reservation_of_the_same_account_is_still_the_orders_name(self):
		order = self.make_order()
		frappe.db.set_value("Hosted Domain", "tsth-acme", "expires_at", state.now() - timedelta(days=2))
		frappe.db.commit()

		self.pay(order)

		self.assertEqual(self.hosting_state(order), "paid")
		self.assertEqual(self.domain("tsth-acme")["status"], "ordered")

	def test_a_name_that_another_account_took_over_is_lost_and_the_payment_stays_booked(self):
		order = self.make_order()
		frappe.db.set_value(
			"Hosted Domain", "tsth-acme", {"account": OTHER, "expires_at": state.now() + timedelta(minutes=9)}
		)
		frappe.db.commit()

		self.pay(order)

		self.assertEqual(self.hosting_state(order), "name_lost")
		self.assertEqual(self.jobs("handover.handover"), [])
		self.assertEqual(
			self.domain("tsth-acme")["status"], "reserved"
		)  # the row of the other account is untouched

	def test_a_name_that_another_order_holds_is_lost_even_for_an_order_of_another_type(self):
		first = self.make_order("tsth-dup")
		self.pay(first)
		# a manual order (not of the cart) with the rental line and the same name: found by the name
		manual = self.make_order("tsth-dup", reserve=False, order_type="Sales")

		self.pay(manual)

		self.assertEqual(self.hosting_state(first), "paid")
		self.assertEqual(self.hosting_state(manual), "name_lost")
		self.assertEqual(self.domain("tsth-dup")["first_order"], first)

	def test_the_hook_calls_no_function_that_commits_in_the_middle_of_the_payment(self):
		order = self.make_order()
		committed = []
		real = frappe.db.commit
		frappe.db.commit = lambda: committed.append(1) or real()
		try:
			handover.on_paid(frappe._dict(reference_doctype="Sales Order", reference_name=order, name="P"))
		finally:
			frappe.db.commit = real

		self.assertEqual(committed, [])


class unittest_patch:
	def __init__(self, module, name, error):
		self.module, self.name, self.error = module, name, error

	def __enter__(self):
		self.original = getattr(self.module, self.name)

		def boom(*args, **kwargs):
			raise self.error

		setattr(self.module, self.name, boom)

	def __exit__(self, *exc):
		setattr(self.module, self.name, self.original)


class FakeMixin:
	def use_fake(self, **kwargs):
		fake = FakeTransport(**kwargs)
		transport.REGISTRY["fake"] = lambda: fake
		self.addCleanup(transport.REGISTRY.pop, "fake", None)
		self.configure(transport="fake")
		return fake


class TestManualHandover(HostedCase):
	def paid(self, name="tsth-acme", **fields):
		order = self.make_order(name, **fields)
		self.pay(order)
		return order

	def test_the_manual_hand_over_stops_at_handed_over_with_the_name_a_tombstone(self):
		order = self.paid()

		self.assertEqual(handover.handover(order), "handed_over")

		self.assertEqual(self.hosting_state(order), "handed_over")
		self.assertEqual(self.domain("tsth-acme"), {"status": "tombstone", "first_order": order})
		self.assertIsNone(frappe.db.get_value("Sales Order", order, cart.LEASE))
		self.assertEqual(self.hosting_state(order), "handed_over")

	def test_the_package_has_the_files_of_the_order_and_the_values_of_the_workflow(self):
		order = self.paid()
		handover.handover(order)

		made = package.build(order, "node1")

		from fossdoc_shop import licensing

		self.assertEqual(made.licence, licensing.file_bytes(licensing.issued_file(order)))
		# the stored file goes out as it was issued, with its byte order mark (Frappe 16 drops it when it decodes a file)
		self.assertTrue(made.licence.startswith(b"\xef\xbb\xbf<FossDocApplicationServerLicense"))
		self.assertEqual(made.init_name, "tsth-acme.fossdoc.com.json")
		self.assertEqual(json.loads(made.init), {"admin_email": ADMIN})
		self.assertEqual(made.order_ref, order)
		self.assertEqual(made.inputs()["domain"], "tsth-acme.fossdoc.com")
		self.assertEqual(made.department, "Acme")  # the licence owner is the organisation of the order
		self.assertEqual(made.action, "deploy")

	def test_the_licence_ends_a_term_after_the_payment_and_not_after_the_call(self):
		order = self.make_order()
		paid_at = state.utcnow() - timedelta(days=10)
		self.pay(order, paid_at=paid_at)

		handover.handover(order)  # the licence is made here, from the stored payment time

		from fossdoc_shop import licensing

		content = frappe.get_doc("File", licensing.issued_file(order)).get_content()
		end = licensing.expiry_of(content.encode("utf-8") if isinstance(content, str) else content)
		expected = paid_at.replace(microsecond=0) + licensing.relativedelta(months=2)
		self.assertEqual(end, expected)

	def test_a_missing_licence_is_for_the_owner_at_once_and_is_not_retried(self):
		from fossdoc_shop import licensing

		licensing.license_key = lambda: ""
		order = self.paid()

		self.assertEqual(handover.handover(order), "unknown")

		self.assertEqual(
			self.row(order, cart.STATE, cart.ATTEMPT, cart.NOTE),
			{"hosting_state": "unknown", "hosting_attempt": 0, "hosting_note": "licence"},
		)
		self.assertEqual(handover.handover(order), "skipped")  # nothing waits for the attempts to be used up
		self.assertEqual(self.domain("tsth-acme")["status"], "ordered")  # nothing was shown to the owner
		licensing.license_key = lambda: self.key
		self.assertTrue(handover.requeue(order))  # the owner mends the key and sends it again
		self.assertEqual(handover.handover(order), "handed_over")

	def test_an_order_with_a_licensed_line_besides_the_rental_goes_to_the_owner_without_a_licence(self):
		self.configure(enabled=0)  # the checkout refuses such an order; this one slipped in before the check
		order = self.paid(items=((RENTAL, 3), ("FD-SEAT", 2)))
		self.configure(enabled=1)

		self.assertEqual(handover.handover(order), "unknown")
		self.assertEqual(frappe.db.get_value("Sales Order", order, cart.NOTE), "licence")

	def test_the_owner_marks_the_server_done_and_a_late_failed_never_overwrites_it(self):
		order = self.paid()
		handover.handover(order)
		attempt = frappe.db.get_value("Sales Order", order, cart.ATTEMPT)

		self.assertTrue(handover.mark(order, "started", None, attempt))
		self.assertTrue(handover.mark(order, "done"))
		self.assertFalse(handover.mark(order, "failed", "late", attempt))
		self.assertFalse(handover.apply_result(order, "unknown", attempt))
		self.assertFalse(handover.apply_result(order, "refused", attempt, by_owner=True))
		self.assertFalse(handover.mark(order, "done"))

		self.assertEqual(self.hosting_state(order), "done")
		self.assertEqual(self.domain("tsth-acme")["status"], "tombstone")

	def test_a_result_of_an_old_attempt_changes_nothing_but_done_is_taken_from_any_attempt(self):
		order = self.paid()
		handover.handover(order)
		frappe.db.set_value("Sales Order", order, cart.ATTEMPT, 4)
		frappe.db.commit()

		self.assertFalse(handover.apply_result(order, "failed", 2))
		self.assertEqual(self.hosting_state(order), "handed_over")
		self.assertTrue(handover.apply_result(order, "done", 2))
		self.assertEqual(self.hosting_state(order), "done")

	def test_nothing_is_started_or_done_from_a_name_that_waits_for_the_customer(self):
		first = self.paid("tsth-dup")
		manual = self.make_order("tsth-dup", reserve=False, order_type="Sales")
		self.pay(manual)

		self.assertEqual(self.hosting_state(manual), "name_lost")
		for result in handover.RESULTS:
			self.assertFalse(handover.apply_result(manual, result, 0), result)
		self.assertEqual(handover.handover(manual), "skipped")
		self.assertEqual(self.hosting_state(first), "paid")

	def test_the_owner_refusing_the_name_blocks_it_and_the_customer_may_choose_again(self):
		order = self.paid()
		handover.handover(order)

		self.assertTrue(handover.mark(order, "refused", "exists on the host"))

		self.assertEqual(self.hosting_state(order), "refused")
		self.assertEqual(self.domain("tsth-acme")["status"], "blocked")
		self.assertEqual(handover.choose_name(order, "tsth-fresh"), "ok")
		self.assertEqual(self.hosting_state(order), "paid")
		self.assertEqual(frappe.db.get_value("Sales Order", order, cart.SUBDOMAIN), "tsth-fresh")
		self.assertEqual(self.domain("tsth-fresh"), {"status": "ordered", "first_order": order})
		self.assertEqual(self.domain("tsth-acme")["status"], "blocked")  # never offered again
		self.assertEqual(len(self.jobs("handover.handover")), 2)

	def refused_order(self):
		order = self.paid()
		handover.handover(order)
		handover.mark(order, "refused", "exists on the host")
		return order

	def test_the_new_name_of_a_refused_order_is_checked_against_the_reserved_list_and_the_dns(self):
		order = self.refused_order()
		self.dns["tsth-busy"] = "taken"

		self.assertEqual(handover.choose_name(order, "forum"), "taken")  # the list of the settings
		with self.assertRaises(frappe.ValidationError):
			handover.choose_name(order, "admin")  # a name of the hosting breaks the rules before the lists
		self.assertEqual(handover.choose_name(order, "tsth-busy"), "taken")  # it answers in DNS
		self.assertEqual(self.dns_calls, ["tsth-busy.fossdoc.com"])  # reserved names ask no DNS
		self.assertEqual(self.hosting_state(order), "refused")  # nothing was claimed
		self.assertFalse(frappe.db.exists("Hosted Domain", "tsth-busy"))

	def test_a_new_name_whose_dns_lookup_failed_is_kept_and_marked_for_the_owner(self):
		order = self.refused_order()
		self.dns["tsth-fresh"] = "unknown"

		self.assertEqual(handover.choose_name(order, "tsth-fresh"), "ok")

		self.assertEqual(frappe.db.get_value("Hosted Domain", "tsth-fresh", "dns_check"), "unknown")
		self.assertEqual(self.hosting_state(order), "paid")

	def test_a_name_refused_by_the_host_itself_is_not_blocked_by_the_shop(self):
		order = self.paid()
		attempt = state.claim(order)

		handover.apply_result(order, "refused", attempt, reason="host_refused")

		self.assertEqual(self.hosting_state(order), "refused")
		self.assertEqual(self.domain("tsth-acme")["status"], "ordered")

	def test_the_owner_can_send_a_failed_order_through_the_hand_over_again(self):
		order = self.paid()
		handover.handover(order)
		attempt = frappe.db.get_value("Sales Order", order, cart.ATTEMPT)
		handover.mark(order, "failed", "the host was down", attempt)

		self.assertTrue(handover.requeue(order))
		self.assertEqual(self.hosting_state(order), "paid")
		self.assertFalse(handover.requeue(order))
		self.assertEqual(handover.handover(order), "handed_over")

	def test_the_owner_marks_a_done_server_suspended_or_removed_and_back(self):
		order = self.paid()
		handover.handover(order)
		self.assertFalse(handover.set_instance(order, "suspended"))  # not before done
		handover.mark(order, "done")

		self.assertTrue(handover.set_instance(order, "suspended"))
		self.assertEqual(frappe.db.get_value("Sales Order", order, cart.INSTANCE), "suspended")
		self.assertTrue(handover.set_instance(order, ""))
		with self.assertRaises(ValueError):
			handover.set_instance(order, "gone")


class TestChooseName(HostedCase):
	def lost(self):
		order = self.make_order()
		frappe.db.set_value(
			"Hosted Domain", "tsth-acme", {"account": OTHER, "expires_at": state.now() + timedelta(minutes=9)}
		)
		frappe.db.commit()
		self.pay(order)
		self.assertEqual(self.hosting_state(order), "name_lost")
		return order

	def test_the_customer_picks_another_name_and_the_order_goes_on_to_the_hand_over(self):
		order = self.lost()

		self.assertEqual(handover.choose_name(order, "tsth-second"), "ok")

		self.assertEqual(self.hosting_state(order), "paid")
		self.assertEqual(
			self.row(order, cart.SUBDOMAIN, cart.ADMIN_EMAIL, cart.ORG_NAME),
			{"hosting_subdomain": "tsth-second", "hosting_admin_email": ADMIN, "hosting_org_name": "Acme"},
		)
		self.assertEqual(self.domain("tsth-second"), {"status": "ordered", "first_order": order})
		self.assertEqual(handover.handover(order), "handed_over")
		self.assertEqual(self.domain("tsth-second")["status"], "tombstone")

	def test_a_name_that_is_not_free_or_not_valid_is_refused_and_the_order_still_waits(self):
		order = self.lost()
		self.reserve("tsth-held", OTHER)  # live, another account
		self.reserve("tsth-gone", OTHER, status="tombstone")

		self.assertEqual(handover.choose_name(order, "tsth-held"), "taken")
		self.assertEqual(handover.choose_name(order, "tsth-gone"), "taken")
		with self.assertRaises(frappe.ValidationError):
			handover.choose_name(order, "Bad_Name")

		self.assertEqual(self.hosting_state(order), "name_lost")

	def test_an_expired_reservation_of_another_account_can_be_taken(self):
		order = self.lost()
		self.reserve("tsth-old", OTHER, minutes=-5)

		self.assertEqual(handover.choose_name(order, "tsth-old"), "ok")
		self.assertEqual(self.domain("tsth-old")["first_order"], order)

	def test_an_order_that_does_not_wait_for_a_name_cannot_choose(self):
		order = self.make_order()
		self.pay(order)

		with self.assertRaises(frappe.ValidationError):
			handover.choose_name(order, "tsth-second")

	def test_a_second_press_is_served_after_the_first_and_does_nothing(self):
		order = self.lost()

		handover.choose_name(order, "tsth-second")
		with self.assertRaises(frappe.ValidationError):
			handover.choose_name(order, "tsth-third")

		self.assertEqual(frappe.db.get_value("Sales Order", order, cart.SUBDOMAIN), "tsth-second")
		self.assertFalse(frappe.db.exists("Hosted Domain", "tsth-third"))

	def test_the_method_is_for_a_user_who_may_read_the_order(self):
		order = self.lost()
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			api.choose_name(order, "tsth-second")
		frappe.set_user(OTHER)  # a user of no customer
		with self.assertRaises(frappe.PermissionError):
			api.choose_name(order, "tsth-second")
		frappe.set_user("Administrator")

		self.assertEqual(self.hosting_state(order), "name_lost")


class TestChooseNameMethod(HostedCase):
	@staticmethod
	def drop_portal_user(customer):
		frappe.db.delete("Portal User", {"parent": customer})
		frappe.get_doc("User", ADMIN).remove_roles("Customer")
		frappe.db.commit()

	def test_a_real_portal_user_of_the_customer_picks_a_name_and_a_user_of_no_customer_cannot(self):
		order = self.make_order()
		frappe.db.set_value(
			"Hosted Domain", "tsth-acme", {"account": OTHER, "expires_at": state.now() + timedelta(minutes=9)}
		)
		self.pay(order)
		# a portal user of the Customer: the role Customer and a row of the portal users of the Customer
		frappe.get_doc("User", ADMIN).add_roles("Customer")
		customer = frappe.get_doc("Customer", self.customer)
		customer.append("portal_users", {"user": ADMIN})
		customer.save(ignore_permissions=True)
		self.addCleanup(self.drop_portal_user, customer.name)
		frappe.db.commit()

		frappe.set_user(OTHER)  # no contact: not the customer's user
		with self.assertRaises(frappe.PermissionError):
			api.choose_name(order, "tsth-second")
		frappe.set_user(ADMIN)  # the real permission rule of the portal pages, nothing patched
		answer = api.choose_name(order, "tsth-second", lang="en")

		self.assertEqual(answer, {"subdomain": "tsth-second"})
		self.assertEqual(self.hosting_state(order), "paid")

	def test_a_user_who_may_read_the_order_picks_a_name_and_the_page_gets_the_answer(self):
		order = self.make_order()
		frappe.db.set_value(
			"Hosted Domain", "tsth-acme", {"account": OTHER, "expires_at": state.now() + timedelta(minutes=9)}
		)
		frappe.db.commit()
		self.pay(order)
		frappe.set_user(ADMIN)

		with patch("erpnext.controllers.website_list_for_contact.has_website_permission", return_value=True):
			answer = api.choose_name(order, "tsth-second", lang="en")
			with self.assertRaises(frappe.ValidationError):
				api.choose_name(order, "tsth-third", lang="en")  # the order no longer waits for a name

		self.assertEqual(answer, {"subdomain": "tsth-second"})
		self.assertEqual(frappe.db.get_value("Sales Order", order, cart.SUBDOMAIN), "tsth-second")

	def test_a_taken_name_is_told_in_the_words_of_the_cart(self):
		order = self.make_order()
		frappe.db.set_value(
			"Hosted Domain", "tsth-acme", {"account": OTHER, "expires_at": state.now() + timedelta(minutes=9)}
		)
		self.pay(order)
		self.reserve("tsth-held", OTHER)
		frappe.set_user(ADMIN)

		with (
			patch("erpnext.controllers.website_list_for_contact.has_website_permission", return_value=True),
			self.assertRaises(frappe.ValidationError),
		):
			api.choose_name(order, "tsth-held", lang="en")

		self.assertIn("not available", frappe.local.message_log[-1]["message"])


class TestFlaggedFailures(HostedCase):
	def test_an_error_while_taking_the_name_flags_the_order_for_the_owner_and_is_not_retried(self):
		order = self.make_order()

		with unittest_patch(handover, "take_name", RuntimeError(f"db {ADMIN}")):
			self.pay(order)

		self.assertEqual(self.hosting_state(order), "failed")
		self.assertEqual(frappe.db.get_value("Sales Order", order, cart.NOTE), "name_error")
		self.assertEqual(self.jobs("handover.handover"), [])
		self.assertEqual(handover.handover(order), "skipped")  # the job does not pick a `failed` order
		logs = json.dumps(frappe.get_all("Error Log", fields=["error", "method"]), default=str)
		self.assertNotIn(ADMIN, logs)

	def test_the_owner_asking_again_starts_the_attempts_from_zero(self):
		order = self.make_order()
		self.pay(order)
		frappe.db.set_value("Sales Order", order, {cart.STATE: "failed", cart.ATTEMPT: 2})
		frappe.db.commit()

		self.assertTrue(handover.requeue(order))

		self.assertEqual(frappe.db.get_value("Sales Order", order, cart.ATTEMPT), 0)

	def test_a_lost_name_is_flagged_for_the_owner_at_once(self):
		from fossdoc_shop.hosting import desk

		order = self.make_order()
		frappe.db.set_value(
			"Hosted Domain", "tsth-acme", {"account": OTHER, "expires_at": state.now() + timedelta(minutes=9)}
		)
		frappe.db.commit()
		self.pay(order)

		self.assertEqual(desk.orders()["groups"]["name_lost"][0]["attention"], "name_lost")


class TestRaces(FakeMixin, HostedCase):
	def test_of_many_concurrent_claims_only_one_proceeds(self):
		order = self.make_order()
		self.pay(order)
		site = frappe.local.site

		results, errors = run_threads(site, [lambda: state.claim(order) for _ in range(8)])

		self.assertEqual(errors, [])
		self.assertEqual(sorted(r for r in results if r is not None), [0])
		self.assertEqual(self.hosting_state(order), "handing_over")

	def test_the_hook_and_the_job_running_together_launch_once(self):
		fake = self.use_fake()
		order = self.make_order()
		self.pay(order)
		site = frappe.local.site

		results, errors = run_threads(site, [lambda: handover.handover(order) for _ in range(6)])

		self.assertEqual(errors, [])
		self.assertEqual(sorted(results).count("skipped"), 5)
		self.assertEqual([c for c, _ in fake.calls].count("prepare"), 1)
		self.assertEqual(len(fake.launched), 1)

	def test_a_claim_whose_lease_ran_out_is_taken_with_a_higher_attempt_and_the_old_runner_is_ignored(self):
		order = self.make_order()
		self.pay(order)
		first = state.claim(order)
		self.assertIsNone(state.claim(order))  # the lease is alive
		frappe.db.set_value("Sales Order", order, cart.LEASE, state.now() - timedelta(minutes=1))
		frappe.db.commit()

		second = state.claim(order)

		self.assertEqual((first, second), (0, 1))
		self.assertFalse(handover.apply_result(order, "failed", first))  # the dead runner's report is old
		self.assertEqual(self.hosting_state(order), "handing_over")

	def test_two_payments_at_once_start_one_hand_over(self):
		order = self.make_order()
		site = frappe.local.site
		request = frappe._dict(reference_doctype="Sales Order", reference_name=order, name="P")

		_results, errors = run_threads(site, [lambda: handover.on_paid(request) for _ in range(5)])

		self.assertEqual(errors, [])
		self.assertEqual(len(self.jobs("handover.handover")), 1)
		self.assertEqual(self.hosting_state(order), "paid")
		self.assertEqual(self.domain("tsth-acme")["first_order"], order)

	def test_two_orders_of_one_name_paid_together_one_gets_it(self):
		first = self.make_order("tsth-dup")
		second = self.make_order("tsth-dup", reserve=False, order_type="Sales")
		site = frappe.local.site

		_results, errors = run_threads(
			site,
			[
				lambda o=o: handover.on_paid(frappe._dict(reference_doctype="Sales Order", reference_name=o))
				for o in (first, second)
			],
		)

		self.assertEqual(errors, [])
		self.assertEqual(
			sorted([self.hosting_state(first), self.hosting_state(second)]), ["name_lost", "paid"]
		)


class TestRetryJob(FakeMixin, HostedCase):
	def test_the_job_takes_the_paid_orders_and_the_ones_whose_lease_ran_out_only(self):
		paid = self.make_order("tsth-one")
		self.pay(paid)
		alive = self.make_order("tsth-two")
		self.pay(alive)
		state.claim(alive)
		dead = self.make_order("tsth-three")
		self.pay(dead)
		state.claim(dead)
		frappe.db.set_value("Sales Order", dead, cart.LEASE, state.now() - timedelta(minutes=1))
		done = self.make_order("tsth-four")
		self.pay(done)
		handover.handover(done)
		frappe.db.commit()
		self.enqueued.clear()

		handover.retry()

		self.assertEqual(sorted(kw["order"] for kw in self.jobs("handover.handover")), sorted([paid, dead]))

	def test_the_job_is_in_the_schedule_every_five_minutes(self):
		self.assertIn(
			"fossdoc_shop.hosting.handover.retry", frappe.get_hooks("scheduler_events")["cron"]["*/5 * * * *"]
		)

	def test_a_dead_runner_is_replaced_by_the_job_and_the_order_is_handed_over_once(self):
		fake = self.use_fake()
		order = self.make_order()
		self.pay(order)
		state.claim(order)  # a runner that died with the order
		frappe.db.set_value("Sales Order", order, cart.LEASE, state.now() - timedelta(minutes=1))
		frappe.db.commit()

		self.assertEqual(handover.handover(order), "started")
		self.assertEqual(handover.handover(order), "skipped")

		self.assertEqual(len(fake.launched), 1)
		self.assertEqual(frappe.db.get_value("Sales Order", order, cart.ATTEMPT), 1)


class TestFakeTransport(FakeMixin, HostedCase):
	def paid(self):
		order = self.make_order()
		self.pay(order)
		return order

	def test_prepare_then_launch_then_the_hosts_result_ends_in_done(self):
		fake = self.use_fake()
		order = self.paid()

		self.assertEqual(handover.handover(order), "started")

		self.assertEqual(
			[c for c, _ in fake.calls], ["prepare", "launch"]
		)  # launch only after prepare succeeded
		self.assertEqual(self.hosting_state(order), "started")
		self.assertEqual(fake.violations, [])
		made = package.build(order)
		self.assertEqual(sorted(fake.inbox), sorted([made.licence_name, "tsth-acme.fossdoc.com.json"]))
		self.assertRegex(made.licence_name, r"^l-tsth-acme-[0-9a-f]{12}\.xml$")
		handover.apply_result(order, "done", frappe.db.get_value("Sales Order", order, cart.ATTEMPT))
		self.assertEqual(self.hosting_state(order), "done")
		self.assertFalse(
			[m for m, _ in self.enqueued if "ready" in m]
		)  # the host mails the buyer: the shop sends nothing

	def test_the_inputs_of_the_launch_carry_names_and_words_and_no_address_or_content(self):
		fake = self.use_fake()
		order = self.paid()
		handover.handover(order)

		(inputs,) = fake.launched
		text = json.dumps(inputs)
		self.assertNotIn(ADMIN, text)
		self.assertNotIn("Acme", text)
		self.assertNotIn("<", text)  # no XML
		self.assertEqual(sorted(inputs), ["action", "domain", "licence_file", "order_ref"])
		self.assertEqual(inputs["domain"], "tsth-acme.fossdoc.com")
		self.assertEqual((inputs["action"], inputs["order_ref"]), ("deploy", order))

	def test_a_clear_failure_of_prepare_is_tried_again_with_the_attempt_one_higher_and_nothing_is_launched(
		self,
	):
		fake = self.use_fake(script={"prepare": [transport.Result(transport.FAILED, "no_connection")]})
		order = self.paid()

		self.assertEqual(handover.handover(order), "released")
		self.assertEqual(self.hosting_state(order), "paid")
		self.assertEqual(frappe.db.get_value("Sales Order", order, cart.ATTEMPT), 1)
		self.assertEqual(fake.launched, [])
		self.assertEqual(handover.handover(order), "started")
		self.assertEqual(len(fake.launched), 1)

	def test_an_unclear_launch_is_never_sent_again_and_the_order_stays_handed_over_with_a_flag(self):
		fake = self.use_fake(script={"launch": [transport.Result(transport.UNKNOWN, "timeout")]})
		order = self.paid()

		self.assertEqual(handover.handover(order), "unknown")
		handover.retry()
		self.assertEqual(handover.handover(order), "skipped")

		self.assertEqual(self.hosting_state(order), "handed_over")
		self.assertEqual(frappe.db.get_value("Sales Order", order, cart.NOTE), "launch_unknown")
		self.assertEqual([c for c, _ in fake.calls].count("launch"), 1)

	def test_a_launch_that_raises_is_unknown_too(self):
		fake = self.use_fake(script={"launch": [RuntimeError(f"boom {ADMIN}")]})
		order = self.paid()

		self.assertEqual(handover.handover(order), "unknown")

		self.assertEqual(self.hosting_state(order), "handed_over")
		self.assertEqual([c for c, _ in fake.calls].count("launch"), 1)
		logs = json.dumps(frappe.get_all("Error Log", fields=["error", "method"]), default=str)
		self.assertNotIn(ADMIN, logs)

	def test_a_name_found_in_the_done_inbox_goes_to_the_owner_as_unknown_and_is_never_launched(self):
		fake = self.use_fake(script={"prepare": [transport.Result(transport.UNKNOWN, "already_done")]})
		order = self.paid()

		self.assertEqual(handover.handover(order), "unknown")

		self.assertEqual(self.hosting_state(order), "unknown")
		self.assertEqual(fake.launched, [])
		self.assertTrue(handover.requeue(order))  # the owner decides

	def test_a_host_that_refuses_the_name_leaves_the_order_for_the_customer(self):
		self.use_fake(script={"prepare": [transport.Result(transport.REFUSED, "name_exists")]})
		order = self.paid()

		self.assertEqual(handover.handover(order), "refused")

		self.assertEqual(self.hosting_state(order), "refused")
		self.assertEqual(frappe.db.get_value("Sales Order", order, cart.NOTE), "name_exists")

	def test_the_same_name_with_other_bytes_is_refused_and_not_overwritten(self):
		fake = self.use_fake(inbox={"tsth-acme.fossdoc.com.json": b"{}"})
		order = self.paid()

		self.assertEqual(handover.handover(order), "refused")

		self.assertEqual(fake.inbox["tsth-acme.fossdoc.com.json"], b"{}")
		self.assertEqual(fake.launched, [])

	def test_an_error_inside_the_prepare_is_a_clear_failure_without_the_text_of_the_error_in_the_log(self):
		self.use_fake(script={"prepare": [RuntimeError(f"cannot write {ADMIN}")]})
		order = self.paid()

		self.assertEqual(handover.handover(order), "released")

		logs = json.dumps(frappe.get_all("Error Log", fields=["error", "method"]), default=str)
		self.assertNotIn(ADMIN, logs)

	def test_a_setting_that_names_a_transport_that_is_not_there_works_as_manual_and_is_flagged(self):
		self.configure(transport="automatic")
		order = self.paid()

		self.assertEqual(handover.handover(order), "handed_over")

		self.assertEqual(frappe.db.get_value("Sales Order", order, cart.NOTE), "transport_fallback")


class TestLostNameLetter(HostedCase):
	"""The letter of the payment must not promise a server when the name was lost (plan 3.3: choose another one)."""

	def paid_letter(self, order, lang):
		from fossdoc_shop import overrides

		sent = []
		request = frappe.get_doc(
			{
				"doctype": "Payment Request",
				"name": "PAY-X",
				"reference_doctype": "Sales Order",
				"reference_name": order,
				"email_to": ADMIN,
				"currency": "USD",
				"grand_total": 3,
			}
		)
		frappe.db.set_value("Sales Order", order, "language", lang)
		with (
			patch.object(overrides.PaymentRequest.__mro__[1], "set_as_paid", lambda self: "pe"),
			patch("fossdoc_shop.overrides.issue_license", lambda *a, **k: None),
			patch.object(frappe, "sendmail", lambda **kw: sent.append(kw)),
			patch.object(frappe, "attach_print", lambda *a, **k: {"fname": "x.pdf", "fcontent": b""}),
		):
			request.set_as_paid()
		return sent

	def lose(self, order_name="tsth-acme"):
		frappe.db.set_value(
			"Hosted Domain", order_name, {"account": OTHER, "expires_at": state.now() + timedelta(minutes=9)}
		)
		frappe.db.commit()

	def test_a_lost_name_gets_a_letter_that_asks_for_another_name_in_each_language_and_once(self):
		texts = {
			"uk": "Обрана вами адреса більше недоступна",
			"ru": "Выбранный вами адрес больше недоступен",
			"en": "The address you chose is no longer available",
		}
		for lang, expected in texts.items():
			with self.subTest(lang):
				order = self.make_order(f"tsth-{lang}")
				self.lose(f"tsth-{lang}")

				sent = self.paid_letter(order, lang)

				self.assertEqual(self.hosting_state(order), "name_lost")
				self.assertEqual(len(sent), 1)
				self.assertIn(expected, sent[0]["message"])
				self.assertNotIn("is being created", sent[0]["message"])
				self.assertNotIn("готується", sent[0]["message"])
				self.assertIn(order, sent[0]["message"])  # the link to the order page
				self.assertEqual(sent[0]["recipients"], [ADMIN])

	def test_a_name_that_is_ours_keeps_the_text_that_the_server_is_being_prepared(self):
		order = self.make_order()

		sent = self.paid_letter(order, "en")

		self.assertEqual(self.hosting_state(order), "paid")
		self.assertIn("Your server is being created", sent[0]["message"])
		self.assertNotIn("no longer available", sent[0]["message"])
