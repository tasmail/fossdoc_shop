"""M6: one payment pays for one month. Every payment makes a new licence; a server has a paid end (what the customer sees)
and a licence end (the paid end plus a buffer of months: never shown). New server, renewal and added seats."""

import json
from datetime import datetime, timedelta
from unittest.mock import patch

import frappe

from fossdoc_shop import licensing, overrides, payment
from fossdoc_shop.hosting import api, cart, desk, handover, plan, servers, state, status, store
from fossdoc_shop.tests.hosting_case import ADMIN, OTHER, RENTAL, HostedCase, run_threads
from fossdoc_shop.tests.seed import use_language

PAID = datetime(2026, 1, 31, 10, 30, 15)


def licence_of(order):
	file = licensing.issued_file(order)
	content = frappe.get_doc("File", file).get_content()
	return content.encode() if isinstance(content, str) else content


class PlanCase(HostedCase):
	def setUp(self):
		super().setUp()
		# the dates of these tests are in the past of the real clock: the check that added seats are not sold when the licence
		# is about to end is tested apart, with its own clock
		for target, name in ((servers, "licence_ends_soon"), (handover, "licence_ended_before_launch")):
			patcher = patch.object(target, name, lambda *a: False)
			patcher.start()
			self.addCleanup(patcher.stop)

	def server(self, name="tsth-acme"):
		return frappe.db.get_value(
			"Hosted Domain",
			name,
			["seats", "paid_until", "valid_until", "topup_order"],
			as_dict=True,
		)

	def kept(self, order):
		return frappe.db.get_value(
			"Sales Order", order, [cart.SEATS_AFTER, cart.PAID_UNTIL, cart.ANCHOR_DAY], as_dict=True
		)

	def new_server(self, name="tsth-acme", seats=3, paid_at=PAID, done=True):
		order = self.make_order(name, items=((RENTAL, seats),))
		self.pay(order, paid_at=paid_at)
		licensing.issue_for_order(order, paid_at=paid_at)
		if done:
			handover.handover(order)
			handover.mark(order, "done")
		return order

	def follow_up(self, kind, seats, paid_at, name="tsth-acme"):
		order = self.make_order(
			name,
			items=((RENTAL, seats),),
			reserve=False,
			hosting_action=cart.UPDATE_LICENCE,
			hosting_kind=kind,
		)
		self.pay(order, name=f"PAY-{kind}-{order}", paid_at=paid_at)
		licensing.issue_for_order(order, paid_at=paid_at)
		return order

	def finish(self, order):
		handover.handover(order)
		self.assertTrue(handover.mark(order, "done"))


class TestAMonthAndTheBuffer(PlanCase):
	def test_the_month_is_counted_with_the_last_day_of_a_shorter_month(self):
		self.assertEqual(plan.add_months(datetime(2026, 1, 31, 10, 0, 0), 1), datetime(2026, 2, 28, 10, 0, 0))
		self.assertEqual(
			plan.add_months(datetime(2027, 1, 31, 1, 2, 3, 99), 1), datetime(2027, 2, 28, 1, 2, 3)
		)
		self.assertEqual(plan.add_months(datetime(2026, 3, 15, 8, 0, 0), -1), datetime(2026, 2, 15, 8, 0, 0))

	def test_the_settings_say_one_month_paid_and_one_month_of_buffer_by_default(self):
		meta = frappe.get_meta("Hosting Settings")

		self.assertEqual(str(meta.get_field("rental_months").default), "1")
		self.assertEqual(str(meta.get_field("licence_buffer_months").default), "1")
		config = store.settings()
		self.assertEqual((config["rental_months"], config["licence_buffer_months"]), (1, 1))

	def test_a_new_server_is_paid_for_a_month_and_its_licence_ends_a_buffer_later(self):
		order = self.new_server(done=False)

		kept = self.kept(order)
		self.assertEqual(kept[cart.PAID_UNTIL], datetime(2026, 2, 28, 10, 30, 15))
		self.assertEqual(kept[cart.SEATS_AFTER], 3)
		self.assertEqual(
			licensing.expiry_of(licence_of(order)), datetime(2026, 3, 31, 10, 30, 15)
		)  # the 31st again

	def test_the_buffer_is_a_setting_of_whole_months_and_zero_is_none(self):
		for buffer, end in ((0, datetime(2026, 2, 28, 10, 30, 15)), (3, datetime(2026, 5, 31, 10, 30, 15))):
			frappe.db.set_single_value("Hosting Settings", "licence_buffer_months", buffer)
			frappe.clear_cache(doctype="Hosting Settings")
			order = self.make_order(f"tsth-b{buffer}")
			licensing.issue_for_order(order, paid_at=PAID)
			with self.subTest(buffer=buffer):
				self.assertEqual(licensing.expiry_of(licence_of(order)), end)
				self.assertEqual(self.kept(order)[cart.PAID_UNTIL], datetime(2026, 2, 28, 10, 30, 15))
		self.addCleanup(frappe.db.set_single_value, "Hosting Settings", "licence_buffer_months", 1)

	def test_the_plan_is_kept_on_the_order_and_a_second_call_gives_the_same_answer(self):
		order = self.new_server(done=False)
		doc = frappe.get_doc("Sales Order", order)

		again = plan.compute(doc, PAID + timedelta(days=40))  # another moment: the kept plan wins

		self.assertEqual((again.seats, again.paid_until), (3, datetime(2026, 2, 28, 10, 30, 15)))
		self.assertEqual(
			licensing.issue_for_order(order, paid_at=PAID + timedelta(days=40)), licensing.issued_file(order)
		)

	def test_a_new_server_has_at_least_two_seats(self):
		use_language(self, "uk")
		with self.assertRaises(frappe.ValidationError) as caught:
			self.make_order("tsth-one1", items=((RENTAL, 1),))
		self.assertIn("2", str(caught.exception))
		self.assertTrue(self.make_order("tsth-two2", items=((RENTAL, 2),)))
		for lang, word in (("uk", "Мінімальна"), ("ru", "Минимальное"), ("en", "The least")):
			use_language(self, lang)
			self.assertIn(word, cart.min_seats_text())


class TestTheNameStepSeats(PlanCase):
	def test_the_name_step_refuses_a_cart_with_one_seat_and_reserves_nothing(self):
		from unittest.mock import patch

		use_language(self, "uk")
		self.configure(enabled=1)
		frappe.set_user(ADMIN)
		for qty, ok in ((1, False), (0, False), (2, True)):
			with (
				patch.object(api.cart, "open_cart_quotation", return_value="QTN-X"),
				patch.object(api.cart, "quotation_has_rental", return_value=True),
				patch.object(api.cart, "quotation_codes", return_value=[RENTAL]),
				patch.object(api.cart, "quotation_rental_qty", return_value=qty),
				patch.object(frappe.db, "set_value", lambda *a, **k: None),
			):
				if ok:
					api.save_cart_fields("tsth-seat2", "Acme")
				else:
					with self.subTest(qty=qty), self.assertRaises(frappe.ValidationError) as caught:
						api.save_cart_fields("tsth-seat1", "Acme")
					self.assertIn("Мінімальна", str(caught.exception))
		self.assertFalse(frappe.db.exists("Hosted Domain", "tsth-seat1"))
		self.assertTrue(frappe.db.exists("Hosted Domain", "tsth-seat2"))


class TestRenewal(PlanCase):
	def test_a_renewal_adds_a_month_to_the_old_paid_end_whatever_the_day_of_the_payment(self):
		self.new_server(seats=3)  # paid until 28 Feb, licence until 28 Mar
		early = self.follow_up("renew", 3, paid_at=PAID + timedelta(days=3))  # 3 Feb: early

		kept = self.kept(early)
		self.assertEqual(
			(kept[cart.SEATS_AFTER], kept[cart.PAID_UNTIL]), (3, datetime(2026, 3, 31, 10, 30, 15))
		)
		self.assertEqual(licensing.expiry_of(licence_of(early)), datetime(2026, 4, 30, 10, 30, 15))
		self.assertIn(b"<MaxUserAccounts>3</MaxUserAccounts>", licence_of(early))
		self.finish(early)
		self.assertEqual(self.server()["paid_until"], datetime(2026, 3, 31, 10, 30, 15))

		late = self.follow_up(
			"renew", 3, paid_at=datetime(2026, 4, 10, 9, 0, 0)
		)  # after the paid end, inside the licence
		self.assertEqual(self.kept(late)[cart.PAID_UNTIL], datetime(2026, 4, 30, 10, 30, 15))  # not 10 May
		self.assertEqual(licensing.expiry_of(licence_of(late)), datetime(2026, 5, 31, 10, 30, 15))

	def test_a_server_that_was_unpaid_for_long_counts_the_month_from_the_payment(self):
		self.new_server(seats=3)  # licence until 28 Mar 2026
		late = self.follow_up("renew", 3, paid_at=datetime(2026, 9, 5, 12, 0, 0))

		kept = self.kept(late)
		self.assertEqual(
			kept[cart.PAID_UNTIL], datetime(2026, 10, 5, 12, 0, 0)
		)  # the fallback: from the payment day
		self.assertEqual(licensing.expiry_of(licence_of(late)), datetime(2026, 11, 5, 12, 0, 0))

	def test_the_plan_says_when_it_fell_back_to_the_payment_day(self):
		self.new_server(seats=3)
		order = self.make_order(
			"tsth-acme",
			items=((RENTAL, 3),),
			reserve=False,
			hosting_action=cart.UPDATE_LICENCE,
			hosting_kind="renew",
		)
		other = self.make_order(
			"tsth-acme",
			items=((RENTAL, 3),),
			reserve=False,
			hosting_action=cart.UPDATE_LICENCE,
			hosting_kind="renew",
		)

		self.assertTrue(
			plan.compute(frappe.get_doc("Sales Order", order), datetime(2026, 9, 5, 12, 0, 0)).fallback
		)
		self.assertFalse(
			plan.compute(frappe.get_doc("Sales Order", other), PAID + timedelta(days=3)).fallback
		)

	def test_a_renewal_pays_all_the_seats_and_nothing_else_is_taken(self):
		self.new_server(seats=3)
		for qty in (1, 2, 4):
			with self.subTest(qty=qty), self.assertRaises(frappe.ValidationError):
				self.make_order(
					"tsth-acme",
					items=((RENTAL, qty),),
					reserve=False,
					hosting_action=cart.UPDATE_LICENCE,
					hosting_kind="renew",
				)

	def test_a_server_made_before_has_its_paid_end_from_the_licence_less_the_buffer(self):
		first = self.new_server(seats=3, done=False)
		frappe.db.set_value(
			"Sales Order", first, {cart.PAID_UNTIL: None, cart.SEATS_AFTER: 0}
		)  # no plan kept: an old order
		frappe.db.set_value(
			"Hosted Domain",
			"tsth-acme",
			{
				"seats": 3,
				"paid_until": None,
				"anchor_day": 0,
				"valid_until": datetime(2026, 3, 28, 10, 30, 15),
				"plan_order": None,  # a server of before: no tail of a chain
				"plan_seats": 0,
				"plan_paid_until": None,
			},
		)
		doc = frappe._dict(
			{
				cart.ACTION: cart.UPDATE_LICENCE,
				cart.KIND: "renew",
				cart.SUBDOMAIN: "tsth-acme",
				"items": [frappe._dict(item_code=RENTAL, qty=3)],
			}
		)

		made = plan.compute(doc, PAID + timedelta(days=3))

		self.assertEqual(made.paid_until, datetime(2026, 3, 28, 10, 30, 15))  # 28 Feb + one month


class TestAddedSeats(PlanCase):
	def test_added_seats_are_paid_for_a_full_month_and_the_dates_do_not_move(self):
		self.new_server(seats=3)
		order = self.follow_up("seats", 2, paid_at=PAID + timedelta(days=10))

		kept = self.kept(order)
		self.assertEqual(
			(kept[cart.SEATS_AFTER], kept[cart.PAID_UNTIL]), (5, datetime(2026, 2, 28, 10, 30, 15))
		)
		self.assertIn(b"<MaxUserAccounts>5</MaxUserAccounts>", licence_of(order))
		self.assertEqual(
			licensing.expiry_of(licence_of(order)), datetime(2026, 3, 31, 10, 30, 15)
		)  # the same end
		self.finish(order)
		row = self.server()
		self.assertEqual((row["seats"], row["paid_until"]), (5, datetime(2026, 2, 28, 10, 30, 15)))

	def test_the_next_renewal_charges_all_the_seats(self):
		self.new_server(seats=3)
		self.finish(self.follow_up("seats", 2, paid_at=PAID + timedelta(days=10)))

		with self.assertRaises(frappe.ValidationError):
			self.make_order(
				"tsth-acme",
				items=((RENTAL, 3),),
				reserve=False,
				hosting_action=cart.UPDATE_LICENCE,
				hosting_kind="renew",
			)
		renew = self.follow_up("renew", 5, paid_at=PAID + timedelta(days=20))
		self.assertEqual(servers.seats_of(renew), 5)
		self.assertEqual(self.kept(renew)[cart.SEATS_AFTER], 5)

	def test_the_added_seats_and_the_total_have_limits(self):
		self.new_server(seats=3)
		row = frappe._dict(seats=3)
		self.assertIsNone(servers.kind_problem(row, "seats", 1))
		self.assertEqual(servers.kind_problem(row, "seats", 0), "seats")
		self.assertEqual(servers.kind_problem(frappe._dict(seats=1), "seats", 0), "seats")
		self.assertIsNone(servers.kind_problem(frappe._dict(seats=1), "seats", 1))  # the total is two
		self.assertEqual(servers.kind_problem(row, "other", 1), "state")
		with self.assertRaises(frappe.ValidationError):
			self.make_order(
				"tsth-acme",
				items=((RENTAL, 0),),
				reserve=False,
				hosting_action=cart.UPDATE_LICENCE,
				hosting_kind="seats",
			)


class TestTheHistory(PlanCase):
	def test_every_order_of_a_server_is_in_its_history_with_what_it_kept(self):
		first = self.new_server(seats=3)
		renew = self.follow_up("renew", 3, paid_at=PAID + timedelta(days=3))
		self.finish(renew)
		seats = self.follow_up("seats", 2, paid_at=PAID + timedelta(days=9))
		self.finish(seats)

		(row,) = servers.rows_of(ADMIN)

		self.assertEqual([o["order"] for o in row["orders"]], [first, renew, seats])
		self.assertEqual([o["kind"] for o in row["orders"]], ["new", "renew", "seats"])
		self.assertEqual([o["seats"] for o in row["orders"]], [3, 3, 5])
		self.assertEqual(
			[o["paid_until"] for o in row["orders"]],
			[
				datetime(2026, 2, 28, 10, 30, 15),
				datetime(2026, 3, 31, 10, 30, 15),
				datetime(2026, 3, 31, 10, 30, 15),
			],
		)
		self.assertTrue(all(o["amount"] is not None and o["date"] for o in row["orders"]))
		self.assertEqual((row["seats"], row["paid_until"]), (5, datetime(2026, 3, 31, 10, 30, 15)))

	def test_the_history_holds_only_the_orders_of_that_server(self):
		self.new_server("tsth-one", seats=3)
		self.new_server("tsth-two", seats=4)

		by_name = {r["subdomain"]: r for r in servers.rows_of(ADMIN)}

		self.assertEqual([o["seats"] for o in by_name["tsth-one"]["orders"]], [3])
		self.assertEqual([o["seats"] for o in by_name["tsth-two"]["orders"]], [4])

	def test_the_answer_of_the_list_has_the_keys_of_the_contract_and_not_the_end_of_the_licence(self):
		self.new_server(seats=3)
		frappe.set_user(ADMIN)
		self.configure(enabled=1)

		(row,) = api.my_servers()["servers"]

		for key in ("subdomain", "address", "seats", "paid_until", "state", "can_change", "orders"):
			self.assertIn(key, row)
		for key in ("order", "kind", "date", "seats", "amount", "paid_until"):
			self.assertIn(key, row["orders"][0])
		self.assertNotIn("valid_until", row)
		licence_end = self.server()["valid_until"]
		self.assertNotEqual(row["paid_until"], licence_end)
		self.assertNotIn(licence_end.strftime("%Y-%m-%d"), json.dumps(row, default=str))


class TestWhatTheCustomerIsTold(PlanCase):
	def test_the_text_of_the_payment_says_the_server_the_seats_and_the_term_for_each_kind(self):
		use_language(self, "uk")
		new = self.make_order("tsth-acme", items=((RENTAL, 3),))
		self.pay(new, paid_at=PAID)
		licensing.issue_for_order(new, paid_at=PAID)
		self.assertEqual(
			status.payment_text(frappe.get_doc("Sales Order", new)),
			"FossDoc: сервер tsth-acme.fossdoc.com, 3 місць, 1 міс.",
		)
		handover.handover(new)
		handover.mark(new, "done")
		renew = self.follow_up("renew", 3, PAID + timedelta(days=3))
		self.finish(renew)
		seats = self.follow_up("seats", 2, PAID + timedelta(days=4))
		self.assertEqual(
			status.payment_text(frappe.get_doc("Sales Order", renew)),
			"FossDoc: сервер tsth-acme.fossdoc.com, 3 місць, продовження на місяць",
		)
		self.assertEqual(
			status.payment_text(frappe.get_doc("Sales Order", seats)),
			"FossDoc: сервер tsth-acme.fossdoc.com, додаткові місця: 2",
		)

	def test_the_request_to_the_bank_carries_that_text_as_its_subject(self):
		use_language(self, "uk")
		order = self.make_order("tsth-acme", items=((RENTAL, 4),))
		holder = frappe._dict(
			reference_doctype="Sales Order", reference_name=order, subject="Payment Request for X"
		)
		holder.get = lambda key, default=None: dict.get(holder, key, default)

		overrides.PaymentRequest.describe_for_the_payer(holder)

		self.assertEqual(holder.subject, "FossDoc: сервер tsth-acme.fossdoc.com, 4 місць, 1 міс.")
		other = frappe._dict(reference_doctype="Sales Invoice", reference_name="X", subject="keep")
		other.get = lambda key, default=None: dict.get(other, key, default)
		overrides.PaymentRequest.describe_for_the_payer(other)
		self.assertEqual(other.subject, "keep")

	def test_what_was_paid_is_said_in_three_languages_and_never_the_end_of_the_licence(self):
		self.new_server(seats=3, done=False)
		order = frappe.get_doc(
			"Sales Order", frappe.db.get_value("Hosted Domain", "tsth-acme", "first_order")
		)
		for lang, text in {
			"uk": "Оплата за місяць: 3 місць, до 28.02.2026",
			"ru": "Оплата за месяц: 3 мест, до 28.02.2026",
			"en": "Payment for a month: 3 seats, until 28.02.2026",
		}.items():
			use_language(self, lang)
			with self.subTest(lang):
				self.assertEqual(status.paid_text_of(order), text)
				self.assertNotIn("28.03.2026", status.paid_text_of(order))
		use_language(self, "uk")
		for kind, seats, paid, expected in (
			(plan.RENEW, 3, "28.03.2026", "Продовження на місяць: 3 місць, до 28.03.2026"),
			(plan.SEATS, 5, "28.02.2026", "Додаткові місця: 2, оплата за місяць; оплачено до 28.02.2026"),
		):
			fake = frappe._dict(items=[frappe._dict(item_code=RENTAL, qty=2 if kind == plan.SEATS else 3)])
			fake.get = lambda key, default=None, f=fake: dict.get(f, key, default)
			day = datetime.strptime(paid, "%d.%m.%Y")
			self.assertEqual(status.paid_text(fake, plan.Plan(kind, seats, day)), expected)

	def test_the_payment_letter_has_the_text_and_the_order_page_shows_the_paid_end_only(self):
		use_language(self, "uk")
		order = self.new_server(seats=3, done=False)
		doc = frappe.get_doc("Sales Order", order)

		info = payment.payment_order(
			frappe._dict(reference_doctype="Sales Order", reference_name=order, get=lambda *a: None)
		)
		block = status.block(doc)

		self.assertEqual(
			info["hosting_payment_text"], "FossDoc: сервер tsth-acme.fossdoc.com, 3 місць, 1 міс."
		)
		self.assertEqual(info["hosting_paid_text"], "Оплата за місяць: 3 місць, до 28.02.2026")
		self.assertEqual(block["paid_until"], datetime(2026, 2, 28, 10, 30, 15))
		self.assertNotIn("28.03.2026", json.dumps([info, block], default=str))
		self.assertNotIn("2026-03-28", json.dumps([info, block], default=str))
		source = frappe.get_app_path("fossdoc_shop", "templates", "payment_mail.html")
		with open(source, encoding="utf-8") as handle:
			html = handle.read()
		self.assertIn("order.hosting_payment_text", html)
		self.assertIn("order.hosting_paid_text", html)


class TestTheCartMethod(PlanCase):
	def setUp(self):
		super().setUp()
		self.configure(enabled=1)

	def call(self, quotation_qty, codes, **kwargs):
		from unittest.mock import patch

		with (
			patch.object(
				api.cart, "open_cart_quotation", return_value="QTN-X" if quotation_qty is not None else None
			),
			patch.object(api.cart, "quotation_has_rental", return_value=bool(quotation_qty)),
			patch.object(api.cart, "quotation_codes", return_value=codes),
			patch.object(api.cart, "quotation_rental_qty", return_value=quotation_qty or 0),
			patch.object(frappe.db, "set_value", lambda *a, **k: None),
		):
			frappe.set_user(ADMIN)
			return api.save_cart_topup("tsth-acme", **kwargs)

	def test_the_server_says_the_line_and_the_front_does_not_compute_a_quantity(self):
		self.new_server(seats=3)

		renew = self.call(None, [], kind="renew")
		seats = self.call(None, [], kind="seats", seats=4)

		self.assertEqual((renew["cart"], renew["line"]), (False, {"item_code": RENTAL, "qty": 3}))
		self.assertEqual((seats["cart"], seats["line"]), (False, {"item_code": RENTAL, "qty": 4}))
		self.assertEqual((renew["kind"], seats["kind"]), ("renew", "seats"))

	def test_the_cart_is_made_the_order_of_the_server_only_with_exactly_that_one_rental_line(self):
		self.new_server(seats=3)

		self.assertFalse(self.call(5, [RENTAL], kind="renew")["cart"])  # another quantity: the front puts 3
		self.assertFalse(self.call(3, [RENTAL, RENTAL], kind="renew")["cart"])
		self.assertTrue(self.call(3, [RENTAL], kind="renew")["cart"])
		self.assertTrue(
			self.call(3, [RENTAL, "FD-DB-mysql"], kind="renew")["cart"]
		)  # the neutral lines are allowed
		self.assertTrue(self.call(2, [RENTAL], kind="seats", seats=2)["cart"])
		use_language(self, "uk")
		with self.assertRaises(frappe.ValidationError) as caught:
			self.call(3, [RENTAL, "FD-PAY-DEVELOPMENT"], kind="renew")
		self.assertIn("окремим замовленням", str(caught.exception))

	def test_a_kind_or_a_number_of_seats_that_is_not_allowed_is_refused(self):
		self.new_server(seats=3)
		for kwargs in (
			{"kind": "other"},
			{"kind": ""},
			{"kind": "seats", "seats": 0},
			{"kind": "seats", "seats": -2},
		):
			with self.subTest(kwargs=kwargs), self.assertRaises(frappe.ValidationError):
				self.call(None, [], **kwargs)

	def test_the_sum_is_the_seats_times_the_price_of_a_seat_for_a_month(self):
		self.new_server(seats=3)
		price_list = frappe.get_all("Price List", filters={"selling": 1}, pluck="name", limit=1)[0]
		currency = frappe.db.get_value("Price List", price_list, "currency") or "USD"
		before = frappe.db.get_single_value("Webshop Settings", "price_list")
		frappe.db.set_single_value("Webshop Settings", "price_list", price_list)
		frappe.db.delete("Item Price", {"item_code": RENTAL, "price_list": price_list})  # of an earlier test
		item_price = frappe.get_doc(
			{
				"doctype": "Item Price",
				"item_code": RENTAL,
				"price_list": price_list,
				"price_list_rate": 225,
				"currency": currency,
				"selling": 1,
			}
		).insert(ignore_permissions=True)
		self.addCleanup(frappe.db.set_single_value, "Webshop Settings", "price_list", before)
		self.addCleanup(frappe.delete_doc, "Item Price", item_price.name, force=True)

		answer = self.call(None, [], kind="renew")
		(row,) = servers.rows_of(ADMIN)

		self.assertEqual((answer["price"], answer["amount"], answer["currency"]), (225.0, 675.0, currency))
		self.assertEqual((row["price"], row["renew_amount"]), (225.0, 675.0))

	def test_the_guards_stay_one_payment_in_flight_the_same_account_and_nothing_for_a_guest(self):
		order = self.new_server(seats=3)
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			api.save_cart_topup("tsth-acme", kind="renew")
		frappe.set_user(OTHER)
		with self.assertRaises(frappe.ValidationError):
			api.save_cart_topup("tsth-acme", kind="renew")
		frappe.set_user("Administrator")
		frappe.db.set_value("Hosted Domain", "tsth-acme", "topup_order", order)
		with self.assertRaises(frappe.ValidationError):
			self.call(None, [], kind="renew")


class TestTheMigration(PlanCase):
	def test_an_old_default_of_two_months_becomes_one_and_a_chosen_value_stays(self):
		from fossdoc_shop.patches import monthly_payment_model as patch

		frappe.db.set_single_value("Hosting Settings", "rental_months", 2)
		patch.execute()
		self.assertEqual(store.settings()["rental_months"], 1)
		frappe.db.set_single_value("Hosting Settings", "rental_months", 5)
		patch.execute()
		self.assertEqual(store.settings()["rental_months"], 5)
		self.addCleanup(frappe.db.set_single_value, "Hosting Settings", "rental_months", 1)

	def test_an_existing_server_keeps_its_licence_end_and_gets_the_paid_end_less_the_buffer(self):
		from fossdoc_shop.patches import monthly_payment_model as patch

		order = self.new_server(seats=3)
		end = datetime(2026, 3, 28, 10, 30, 15)
		frappe.db.set_value(
			"Hosted Domain", "tsth-acme", {"paid_until": None, "valid_until": end, "seats": 0}
		)
		frappe.db.set_value("Sales Order", order, {cart.PAID_UNTIL: None, cart.SEATS_AFTER: 0})

		patch.execute()
		patch.execute()

		row = self.server()
		self.assertEqual(
			(row["valid_until"], row["paid_until"], row["seats"]), (end, datetime(2026, 2, 28, 10, 30, 15), 3)
		)
		self.assertEqual(self.kept(order)[cart.PAID_UNTIL], datetime(2026, 2, 28, 10, 30, 15))
		self.assertEqual(self.kept(order)[cart.SEATS_AFTER], 3)


class Chain(PlanCase):
	"""The orders of one server are a chain (review): each plan starts from the latest earlier paid order."""

	def unpaid(self, kind, qty, name="tsth-acme"):
		return self.make_order(
			name,
			items=((RENTAL, qty),),
			reserve=False,
			hosting_action=cart.UPDATE_LICENCE,
			hosting_kind=kind,
		)

	def pay_issue(self, order, paid_at):
		self.pay(order, name=f"PAY-{order}", paid_at=paid_at)
		return licensing.issue_for_order(order, paid_at=paid_at)

	def licence_text(self, order):
		return licence_of(order).decode("utf-8")


class TestTwoOrdersPaidOneAfterTheOther(Chain):
	def test_two_renewals_that_were_both_made_before_either_was_paid_add_up_to_two_months(self):
		self.new_server(seats=3)  # paid until 28 Feb, anchor the 31st
		first, second = self.unpaid("renew", 3), self.unpaid("renew", 3)  # two tabs

		self.pay_issue(first, PAID + timedelta(days=3))
		self.pay_issue(second, PAID + timedelta(days=4))

		a, b = self.kept(first), self.kept(second)
		self.assertEqual(a[cart.PAID_UNTIL], datetime(2026, 3, 31, 10, 30, 15))
		self.assertEqual(
			b[cart.PAID_UNTIL], datetime(2026, 4, 30, 10, 30, 15)
		)  # two months from 28 Feb, not one
		self.assertEqual((a[cart.SEATS_AFTER], b[cart.SEATS_AFTER]), (3, 3))
		ends = [licensing.expiry_of(licence_of(o)) for o in (first, second)]
		self.assertEqual(ends, [datetime(2026, 4, 30, 10, 30, 15), datetime(2026, 5, 31, 10, 30, 15)])
		self.assertNotEqual(licence_of(first), licence_of(second))  # two licences, in the paid order
		self.assertNotEqual(licensing.issued_file(first), licensing.issued_file(second))

	def test_the_second_waits_for_the_first_and_goes_when_the_first_is_done_never_two_at_once(self):
		self.new_server(seats=3)
		first, second = self.unpaid("renew", 3), self.unpaid("renew", 3)
		self.pay_issue(first, PAID + timedelta(days=3))
		self.pay_issue(second, PAID + timedelta(days=4))

		self.assertEqual(handover.handover(second), "waiting")  # before the first is done: nothing goes
		self.assertEqual(self.hosting_state(second), "paid")
		self.assertEqual(frappe.db.get_value("Sales Order", second, cart.ATTEMPT), 0)  # no attempt was spent
		self.assertEqual(handover.handover(first), "handed_over")
		self.assertEqual(handover.handover(second), "waiting")  # the first is at the host
		self.enqueued.clear()
		self.assertTrue(handover.mark(first, "done"))

		self.assertEqual([kw["order"] for kw in self.jobs("handover.handover")], [second])  # woken at once
		self.assertEqual(handover.handover(second), "handed_over")
		self.assertTrue(handover.mark(second, "done"))
		row = self.server()
		self.assertEqual((row["seats"], row["paid_until"]), (3, datetime(2026, 4, 30, 10, 30, 15)))
		self.assertIsNone(row["topup_order"])

	def test_a_renewal_and_added_seats_chain_in_either_order_of_the_payment(self):
		self.new_server(seats=3)
		renew, seats = self.unpaid("renew", 3), self.unpaid("seats", 2)
		self.pay_issue(renew, PAID + timedelta(days=3))
		self.pay_issue(seats, PAID + timedelta(days=4))

		kept = self.kept(seats)
		self.assertEqual(
			(kept[cart.SEATS_AFTER], kept[cart.PAID_UNTIL]), (5, datetime(2026, 3, 31, 10, 30, 15))
		)
		self.assertIn("<MaxUserAccounts>5</MaxUserAccounts>", self.licence_text(seats))
		self.assertEqual(licensing.expiry_of(licence_of(seats)), licensing.expiry_of(licence_of(renew)))

	def test_added_seats_paid_first_and_a_renewal_of_the_old_seats_after_is_for_the_owner_not_a_short_licence(
		self,
	):
		self.new_server(seats=3)
		seats, renew = self.unpaid("seats", 2), self.unpaid("renew", 3)
		self.pay_issue(seats, PAID + timedelta(days=3))

		self.assertIsNone(
			self.pay_issue(renew, PAID + timedelta(days=4))
		)  # the line pays for 3 of the 5 seats

		self.assertEqual(handover.handover(seats), "handed_over")
		handover.mark(seats, "done")
		self.assertEqual(handover.handover(renew), "unknown")
		self.assertEqual(frappe.db.get_value("Sales Order", renew, cart.NOTE), "licence")
		self.assertEqual(self.hosting_state(renew), "unknown")

	def test_added_seats_twice_add_up_five_and_three_then_two_makes_ten(self):
		self.new_server(seats=5)
		first, second = self.unpaid("seats", 3), self.unpaid("seats", 2)
		self.pay_issue(first, PAID + timedelta(days=3))
		self.pay_issue(second, PAID + timedelta(days=4))

		self.assertEqual(self.kept(first)[cart.SEATS_AFTER], 8)
		self.assertEqual(self.kept(second)[cart.SEATS_AFTER], 10)  # not 5 + 2
		self.assertIn("<MaxUserAccounts>8</MaxUserAccounts>", self.licence_text(first))
		self.assertIn("<MaxUserAccounts>10</MaxUserAccounts>", self.licence_text(second))
		self.assertEqual(self.kept(first)[cart.PAID_UNTIL], self.kept(second)[cart.PAID_UNTIL])
		for order in (first, second):
			handover.handover(order)
			handover.mark(order, "done")
		self.assertEqual(self.server()["seats"], 10)

	def test_a_payment_delivered_twice_is_one_licence_and_does_not_change_the_chain(self):
		self.new_server(seats=3)
		first, second = self.unpaid("renew", 3), self.unpaid("renew", 3)
		file = self.pay_issue(first, PAID + timedelta(days=3))
		plan_then = self.kept(first)

		again = self.pay_issue(first, PAID + timedelta(days=9))  # the webhook again, later

		self.assertEqual(again, file)
		self.assertEqual(self.kept(first), plan_then)
		self.assertEqual(self.hosting_state(first), "paid")
		self.pay_issue(second, PAID + timedelta(days=10))
		self.assertEqual(self.kept(second)[cart.PAID_UNTIL], datetime(2026, 4, 30, 10, 30, 15))

	def test_an_earlier_payment_that_waits_for_the_owner_holds_the_later_ones_and_says_so(self):
		self.new_server(seats=3)
		first, second = self.unpaid("renew", 3), self.unpaid("renew", 3)
		self.pay_issue(first, PAID + timedelta(days=3))
		self.pay_issue(second, PAID + timedelta(days=4))
		frappe.db.set_value("Sales Order", first, cart.STATE, "failed")
		frappe.db.commit()

		self.assertEqual(handover.handover(second), "waiting")

		self.assertEqual(frappe.db.get_value("Sales Order", second, cart.NOTE), "waits_for_earlier")
		self.assertEqual(self.hosting_state(second), "paid")
		row = frappe._dict({cart.STATE: "paid", cart.NOTE: "waits_for_earlier", cart.PAID_AT: state.utcnow()})
		self.assertEqual(desk.attention(row, state.utcnow(), 24), "waits_for_earlier")
		# the owner cannot refuse the earlier one while the later one was planned on it; the owner sends it again
		with self.assertRaises(frappe.ValidationError):
			handover.mark(first, "refused", "given up")
		frappe.db.set_value("Sales Order", first, cart.STATE, "failed")
		self.assertTrue(handover.requeue(first))
		self.assertEqual(handover.handover(first), "handed_over")
		handover.mark(first, "done")
		self.assertEqual(handover.handover(second), "handed_over")

	def test_a_second_payment_is_not_started_while_a_paid_one_of_the_server_is_not_finished(self):
		from unittest.mock import patch

		self.new_server(seats=3)
		first, second = self.unpaid("renew", 3), self.unpaid("renew", 3)
		self.pay_issue(first, PAID + timedelta(days=3))
		frappe.set_user(ADMIN)
		use_language(self, "uk")

		with (
			patch("erpnext.controllers.website_list_for_contact.has_website_permission", return_value=True),
			self.assertRaises(frappe.ValidationError) as caught,
		):
			overrides.make_payment_request(
				dn=second, dt="Sales Order", submit_doc=1, order_type="Shopping Cart"
			)

		self.assertIn("оплачено зміну", str(caught.exception))
		self.assertTrue(servers.in_flight_other(second))
		self.assertFalse(servers.in_flight_other(first))


class TestAddedSeatsNeedAServerThatIsPaid(HostedCase):
	def deployed(self, valid_until):
		order = self.make_order("tsth-acme", items=((RENTAL, 3),))
		self.pay(order)
		handover.handover(order)
		handover.mark(order, "done")
		frappe.db.set_value("Hosted Domain", "tsth-acme", "valid_until", valid_until)
		frappe.db.commit()
		return order

	def row(self):
		return servers.owned("tsth-acme", ADMIN)

	def test_added_seats_are_not_sold_when_the_licence_has_ended_or_ends_within_two_days_and_a_renewal_always_is(
		self,
	):
		self.deployed(state.utcnow() + timedelta(days=1))
		self.assertTrue(servers.licence_ends_soon(self.row()))
		self.assertEqual(servers.kind_problem(self.row(), "seats", 1), "renew_first")
		self.assertIsNone(servers.kind_problem(self.row(), "renew", 3))
		frappe.db.set_value("Hosted Domain", "tsth-acme", "valid_until", state.utcnow() - timedelta(days=30))
		self.assertEqual(servers.kind_problem(self.row(), "seats", 1), "renew_first")
		self.assertIsNone(servers.kind_problem(self.row(), "renew", 3))
		frappe.db.set_value("Hosted Domain", "tsth-acme", "valid_until", state.utcnow() + timedelta(days=3))
		self.assertIsNone(servers.kind_problem(self.row(), "seats", 1))

	def test_the_cart_the_order_the_list_and_the_page_say_renew_first_in_plain_words(self):
		from unittest.mock import patch

		use_language(self, "uk")
		self.configure(enabled=1)
		self.deployed(state.utcnow() - timedelta(days=5))
		frappe.set_user(ADMIN)

		with (
			patch.object(api.cart, "open_cart_quotation", return_value=None),
			self.assertRaises(frappe.ValidationError) as caught,
		):
			api.save_cart_topup("tsth-acme", kind="seats", seats=1)
		self.assertIn("Спочатку продовжіть оплату", str(caught.exception))
		self.assertTrue(
			api.save_cart_topup("tsth-acme", kind="renew")["line"]["qty"] == 3
		)  # a renewal is allowed
		(row,) = api.my_servers()["servers"]
		self.assertEqual((row["can_change"], row["can_add_seats"]), (True, False))
		frappe.set_user("Administrator")
		with self.assertRaises(frappe.ValidationError) as caught:
			self.make_order(
				"tsth-acme",
				items=((RENTAL, 1),),
				reserve=False,
				hosting_action=cart.UPDATE_LICENCE,
				hosting_kind="seats",
			)
		self.assertIn("Спочатку продовжіть оплату", str(caught.exception))
		from pathlib import Path

		html = (
			Path(frappe.get_app_path("fossdoc_shop")) / "templates" / "pages" / "my_servers.html"
		).read_text(encoding="utf-8")
		self.assertIn("{% if not row.can_add_seats %} disabled{% endif %}", html)
		self.assertIn("Спочатку продовжіть оплату", html)

	def test_a_payment_that_meets_a_licence_that_has_ended_is_for_the_owner_not_a_doomed_update(self):
		self.configure(failure_mail="owner-note@example.org")
		order = self.make_order("tsth-acme", items=((RENTAL, 3),))
		self.pay(order, paid_at=PAID)
		licensing.issue_for_order(order, paid_at=PAID)
		handover.handover(order)
		handover.mark(order, "done")  # paid until 28 Feb, the licence ends 31 Mar 2026
		with patch.object(
			servers, "licence_ends_soon", lambda row: False
		):  # the order was made while it was paid
			late = self.make_order(
				"tsth-acme",
				items=((RENTAL, 2),),
				reserve=False,
				hosting_action=cart.UPDATE_LICENCE,
				hosting_kind="seats",
			)
		sent = []
		self.pay(late, name="PAY-LATE", paid_at=datetime(2026, 6, 1, 9, 0, 0))  # after the end of the licence

		self.assertIsNone(licensing.issue_for_order(late, paid_at=datetime(2026, 6, 1, 9, 0, 0)))
		with patch.object(frappe, "sendmail", lambda **kw: sent.append(kw)):
			self.assertEqual(handover.handover(late), "unknown")

		self.assertEqual(frappe.db.get_value("Sales Order", late, cart.NOTE), "licence")
		self.assertEqual(len(sent), 1)
		self.assertEqual(self.client_less_dispatches(), 0)

	def client_less_dispatches(self):
		return int(
			frappe.db.get_value(
				"Sales Order",
				frappe.db.get_value("Sales Order", {"hosting_kind": "seats"}, "name"),
				cart.DISPATCHES,
			)
			or 0
		)


class TestTheDayDoesNotDrift(PlanCase):
	def test_the_month_is_the_anchor_day_or_the_last_day_of_a_shorter_month(self):
		months = [
			(datetime(2026, 1, 31), 1, 31, datetime(2026, 2, 28)),
			(datetime(2026, 2, 28), 1, 31, datetime(2026, 3, 31)),
			(datetime(2026, 3, 31), 1, 31, datetime(2026, 4, 30)),
			(datetime(2026, 4, 30), 1, 31, datetime(2026, 5, 31)),
			(datetime(2026, 8, 31), 1, 31, datetime(2026, 9, 30)),
			(datetime(2027, 12, 31), 2, 31, datetime(2028, 2, 29)),  # a leap year
			(datetime(2028, 2, 29), 12, 29, datetime(2029, 2, 28)),
			(datetime(2028, 1, 30), 1, 30, datetime(2028, 2, 29)),
			(datetime(2026, 3, 15), -1, 15, datetime(2026, 2, 15)),
		]
		for base, step, anchor, expected in months:
			with self.subTest(base=base, step=step):
				self.assertEqual(plan.add_months(base, step, anchor), expected)

	def test_five_renewals_from_the_31st_end_on_the_last_day_each_time_and_on_the_31st_when_there_is_one(
		self,
	):
		self.new_server(seats=3)  # 31 January
		expected = [
			datetime(2026, 3, 31, 10, 30, 15),
			datetime(2026, 4, 30, 10, 30, 15),
			datetime(2026, 5, 31, 10, 30, 15),
			datetime(2026, 6, 30, 10, 30, 15),
			datetime(2026, 7, 31, 10, 30, 15),
		]
		paid_at = PAID + timedelta(days=2)
		for end in expected:
			order = self.follow_up("renew", 3, paid_at=paid_at)
			self.assertEqual(self.kept(order)[cart.PAID_UNTIL], end)
			self.assertEqual(self.kept(order)[cart.ANCHOR_DAY], 31)
			self.finish(order)
			paid_at += timedelta(days=20)
		self.assertEqual(self.server()["paid_until"], expected[-1])
		self.assertEqual(frappe.db.get_value("Hosted Domain", "tsth-acme", "anchor_day"), 31)

	def test_a_leap_year_and_a_thirty_day_month(self):
		first = self.new_server("tsth-leap", seats=3, paid_at=datetime(2028, 1, 29, 8, 0, 0))
		self.assertEqual(self.kept(first)[cart.PAID_UNTIL], datetime(2028, 2, 29, 8, 0, 0))
		renew = self.follow_up("renew", 3, datetime(2028, 2, 10, 8, 0, 0), name="tsth-leap")
		self.assertEqual(self.kept(renew)[cart.PAID_UNTIL], datetime(2028, 3, 29, 8, 0, 0))
		plain = self.new_server("tsth-thirty", seats=3, paid_at=datetime(2027, 1, 30, 8, 0, 0))
		self.assertEqual(self.kept(plain)[cart.PAID_UNTIL], datetime(2027, 2, 28, 8, 0, 0))
		again = self.follow_up("renew", 3, datetime(2027, 2, 20, 8, 0, 0), name="tsth-thirty")
		self.assertEqual(self.kept(again)[cart.PAID_UNTIL], datetime(2027, 3, 30, 8, 0, 0))

	def test_the_buffer_keeps_the_anchor_too(self):
		order = self.new_server(seats=3, done=False)
		frappe.db.set_single_value("Hosting Settings", "licence_buffer_months", 2)
		self.addCleanup(frappe.db.set_single_value, "Hosting Settings", "licence_buffer_months", 1)
		frappe.clear_cache(doctype="Hosting Settings")
		doc = frappe.get_doc("Sales Order", order)

		kept = plan.compute(
			doc, PAID
		)  # the plan the order keeps: its end and the licence end from the anchor

		self.assertEqual(
			(kept.paid_until, kept.expires),
			(datetime(2026, 2, 28, 10, 30, 15), datetime(2026, 4, 30, 10, 30, 15)),
		)


class TestTheDaysOfTheSite(PlanCase):
	def test_the_day_near_midnight_is_the_day_of_the_site_for_the_anchor_and_for_what_the_customer_reads(
		self,
	):
		self.site_zone = "Europe/Kyiv"  # UTC+2 in winter
		use_language(self, "uk")
		# 22:30 UTC on 31 January is 00:30 on 1 February in Kyiv: the customer paid on the 1st
		order = self.new_server(seats=3, paid_at=datetime(2026, 1, 31, 22, 30, 0), done=False)

		kept = self.kept(order)
		self.assertEqual(kept[cart.ANCHOR_DAY], 1)
		self.assertEqual(
			kept[cart.PAID_UNTIL], datetime(2026, 2, 28, 22, 30, 0)
		)  # 1 March 00:30 in Kyiv, as UTC
		doc = frappe.get_doc("Sales Order", order)
		self.assertEqual(status.paid_text_of(doc), "Оплата за місяць: 3 місць, до 01.03.2026")
		self.assertEqual(status.block(doc)["paid_until"], datetime(2026, 3, 1, 0, 30, 0))
		handover.handover(order)
		handover.mark(order, "done")
		(row,) = servers.rows_of(ADMIN)
		self.assertEqual(row["paid_until"].date().isoformat(), "2026-03-01")
		self.assertEqual(row["orders"][0]["date"].isoformat(), "2026-02-01")
		self.assertEqual(row["orders"][0]["paid_until"].date().isoformat(), "2026-03-01")

	def test_a_payment_just_before_midnight_of_the_site_is_still_the_31st(self):
		self.site_zone = "Europe/Kyiv"
		order = self.new_server(
			seats=3, paid_at=datetime(2026, 1, 31, 21, 30, 0), done=False
		)  # 23:30 in Kyiv

		self.assertEqual(self.kept(order)[cart.ANCHOR_DAY], 31)
		self.assertEqual(self.kept(order)[cart.PAID_UNTIL], datetime(2026, 2, 28, 21, 30, 0))

	def test_the_conversion_of_a_moment_goes_there_and_back(self):
		self.site_zone = "Europe/Kyiv"
		moment = datetime(2026, 7, 1, 12, 0, 0)

		self.assertEqual(plan.local(moment), datetime(2026, 7, 1, 15, 0, 0))  # summer time, UTC+3
		self.assertEqual(plan.utc(plan.local(moment)), moment)
		self.assertIsNone(plan.local(None))


class TestTheLimitsOfSeats(PlanCase):
	def test_a_server_has_at_most_a_thousand_seats_for_an_order_for_added_seats_and_for_the_cart(self):
		use_language(self, "uk")
		self.assertEqual(plan.MAX_SEATS, 1000)
		self.assertEqual(
			servers.kind_problem(frappe._dict(seats=990, valid_until=None), "seats", 11), "max_seats"
		)
		self.assertIsNone(servers.kind_problem(frappe._dict(seats=990, valid_until=None), "seats", 10))
		with self.assertRaises(frappe.ValidationError) as caught:
			cart.check_min_seats(1001)
		self.assertIn("1000", str(caught.exception))
		cart.check_min_seats(1000)
		self.assertIn("1000", servers.problem_text("max_seats"))
		for lang, word in (("ru", "Максимальное"), ("en", "The most")):
			use_language(self, lang)
			self.assertIn(word, servers.problem_text("max_seats"))
		order_server = self.new_server(seats=3)
		with self.assertRaises(frappe.ValidationError):
			self.make_order(
				"tsth-acme",
				items=((RENTAL, 1000),),
				reserve=False,
				hosting_action=cart.UPDATE_LICENCE,
				hosting_kind="seats",
			)
		self.assertTrue(order_server)


class TestTwoConnections(Chain):
	"""The plans of two payments that overlap in time (review): the second must see what the first committed."""

	def request(self, order):
		return frappe._dict(reference_doctype="Sales Order", reference_name=order, name=f"PAY-{order}")

	def test_the_second_plan_sees_the_first_even_though_it_began_before_the_first_committed(self):
		import threading
		import time

		self.new_server(seats=3)  # paid until 28 Feb, the 31st
		first, second = self.unpaid("renew", 3), self.unpaid("renew", 3)
		snapshot, planned = threading.Event(), threading.Event()
		first_at, second_at = (
			PAID + timedelta(days=4),
			PAID + timedelta(days=3),
		)  # the second paid EARLIER, locks later

		def one():
			snapshot.wait(15)
			licensing.issue_for_order(first, paid_at=first_at)
			handover.on_paid(self.request(first), first_at)
			planned.set()
			time.sleep(1.0)  # holds the lock of the server, not committed: the second is waiting for it

		def two():
			frappe.db.sql("SELECT COUNT(*) FROM tabFile")  # the snapshot of this transaction is opened now
			snapshot.set()
			planned.wait(15)
			licensing.issue_for_order(second, paid_at=second_at)
			handover.on_paid(self.request(second), second_at)

		_results, errors = run_threads(frappe.local.site, [one, two])

		self.assertEqual(errors, [])
		a, b = self.kept(first), self.kept(second)
		self.assertEqual(a[cart.PAID_UNTIL], datetime(2026, 3, 31, 10, 30, 15))
		self.assertEqual(
			b[cart.PAID_UNTIL], datetime(2026, 4, 30, 10, 30, 15)
		)  # after the first: two months, not one
		paid = {o: frappe.db.get_value("Sales Order", o, cart.PAID_AT) for o in (first, second)}
		self.assertEqual(
			paid[second], paid[first] + timedelta(seconds=1)
		)  # the chain and the host runs agree
		self.assertEqual(servers.earlier_unfinished(second), first)
		self.assertIsNone(servers.earlier_unfinished(first))

	def test_two_seat_additions_that_overlap_add_up(self):
		import threading
		import time

		self.new_server(seats=5)
		first, second = self.unpaid("seats", 3), self.unpaid("seats", 2)
		snapshot, planned = threading.Event(), threading.Event()

		def one():
			snapshot.wait(15)
			licensing.issue_for_order(first, paid_at=PAID + timedelta(days=3))
			handover.on_paid(self.request(first), PAID + timedelta(days=3))
			planned.set()
			time.sleep(1.0)

		def two():
			frappe.db.sql("SELECT COUNT(*) FROM tabFile")
			snapshot.set()
			planned.wait(15)
			licensing.issue_for_order(second, paid_at=PAID + timedelta(days=4))
			handover.on_paid(self.request(second), PAID + timedelta(days=4))

		_results, errors = run_threads(frappe.local.site, [one, two])

		self.assertEqual(errors, [])
		self.assertEqual((self.kept(first)[cart.SEATS_AFTER], self.kept(second)[cart.SEATS_AFTER]), (8, 10))
		self.assertIn("<MaxUserAccounts>10</MaxUserAccounts>", licence_of(second).decode())


class TestTheChainFollowsTheOrderOfThePlans(Chain):
	def test_a_payment_with_an_earlier_moment_that_is_planned_later_goes_after_the_other_not_before_it(self):
		self.new_server(seats=3)
		first, second = self.unpaid("renew", 3), self.unpaid("renew", 3)
		self.pay_issue(first, PAID + timedelta(days=9))

		# the way the payment goes: the licence is made (the plan), then the hook of the payment books it
		licensing.issue_for_order(
			second, paid_at=PAID + timedelta(days=2)
		)  # paid earlier by the clock, planned after
		self.pay(second, name="PAY-SECOND", paid_at=PAID + timedelta(days=2))

		self.assertEqual(self.kept(second)[cart.PAID_UNTIL], datetime(2026, 4, 30, 10, 30, 15))
		self.assertGreater(
			frappe.db.get_value("Sales Order", second, cart.PAID_AT),
			frappe.db.get_value("Sales Order", first, cart.PAID_AT),
		)
		self.assertEqual(
			handover.handover(second), "waiting"
		)  # it does not run first with the seats and dates of the other
		self.assertEqual(handover.handover(first), "handed_over")
		self.assertTrue(handover.mark(first, "done"))
		self.assertEqual(self.server()["paid_until"], datetime(2026, 3, 31, 10, 30, 15))
		self.assertEqual(handover.handover(second), "handed_over")
		self.assertTrue(handover.mark(second, "done"))
		self.assertEqual(
			self.server()["paid_until"], datetime(2026, 4, 30, 10, 30, 15)
		)  # the payment is not lost

	def test_an_order_that_has_no_plan_is_not_planned_again_after_a_later_one_was(self):
		self.new_server(seats=3)
		order = self.unpaid("seats", 1)
		later = self.unpaid("seats", 1)
		frappe.db.set_value(
			"Sales Order", order, cart.PAID_AT, PAID + timedelta(days=3)
		)  # paid, but no licence was made
		self.pay_issue(later, PAID + timedelta(days=5))

		self.assertIsNone(
			plan.compute(frappe.get_doc("Sales Order", order), PAID + timedelta(days=3))
		)  # for the owner

	def test_the_plan_that_an_order_kept_is_not_changed_by_a_repeated_call_when_later_orders_exist(self):
		self.new_server(seats=3)
		first, second = self.unpaid("renew", 3), self.unpaid("renew", 3)
		file = self.pay_issue(first, PAID + timedelta(days=3))
		self.pay_issue(second, PAID + timedelta(days=4))
		kept = self.kept(first)

		self.assertEqual(licensing.issue_for_order(first), file)
		self.assertEqual(self.kept(first), kept)


class TestTheLowerFindings(Chain):
	def test_an_update_marked_done_by_the_owner_without_a_plan_does_not_write_the_added_seats_as_the_total(
		self,
	):
		self.new_server(seats=3)
		order = self.unpaid("seats", 2)
		self.pay(order, name="PAY-X", paid_at=PAID + timedelta(days=3))
		handover.handover(order)
		# the owner found it `unknown` (no licence) and marks it done: no plan is kept on the order
		frappe.db.set_value("Sales Order", order, {cart.SEATS_AFTER: 0, cart.PAID_UNTIL: None})

		servers.record_done(order)

		self.assertEqual(self.server()["seats"], 3)  # not 2

	def test_a_payment_that_is_refused_by_the_host_hands_its_place_to_the_next_one_at_once(self):
		self.new_server(seats=3)
		first, second = self.unpaid("renew", 3), self.unpaid("renew", 3)
		self.pay_issue(first, PAID + timedelta(days=3))
		self.pay(second, name="PAY-2", paid_at=PAID + timedelta(days=4))  # paid, but no plan was made for it
		handover.handover(first)
		self.enqueued.clear()

		self.assertTrue(handover.apply_result(first, "refused", 0, reason="host_refused"))

		self.assertEqual(self.server()["topup_order"], second)
		self.assertEqual([kw["order"] for kw in self.jobs("handover.handover")], [second])


class TestTheLaunchChecksTheEndAgain(HostedCase):
	def test_added_seats_whose_licence_has_ended_by_the_time_they_go_are_marked_and_the_owner_told(self):
		order = self.make_order("tsth-acme", items=((RENTAL, 3),))
		self.pay(order, paid_at=PAID)
		licensing.issue_for_order(order, paid_at=PAID)
		handover.handover(order)
		handover.mark(order, "done")
		with patch.object(servers, "licence_ends_soon", lambda row: False):
			late = self.make_order(
				"tsth-acme",
				items=((RENTAL, 1),),
				reserve=False,
				hosting_action=cart.UPDATE_LICENCE,
				hosting_kind="seats",
			)
		self.pay(late, name="PAY-LATE", paid_at=PAID + timedelta(days=5))
		licensing.issue_for_order(
			late, paid_at=PAID + timedelta(days=5)
		)  # while the server was paid: a licence was made
		self.configure(failure_mail="owner-note@example.org")
		sent = []

		with patch.object(frappe, "sendmail", lambda **kw: sent.append(kw)):
			result = handover.handover(late)  # now (December 2026) the end of that licence is long past

		self.assertEqual(result, "unknown")
		self.assertEqual(frappe.db.get_value("Sales Order", late, cart.NOTE), "licence_ended")
		self.assertEqual(len(sent), 1)
		self.assertEqual(int(frappe.db.get_value("Sales Order", late, cart.DISPATCHES) or 0), 0)

	def test_added_seats_whose_licence_is_still_ahead_go_as_before(self):
		order = self.make_order("tsth-acme", items=((RENTAL, 3),))
		self.pay(order)
		licensing.issue_for_order(order)
		handover.handover(order)
		handover.mark(order, "done")
		late = self.make_order(
			"tsth-acme",
			items=((RENTAL, 1),),
			reserve=False,
			hosting_action=cart.UPDATE_LICENCE,
			hosting_kind="seats",
		)
		self.pay(late, name="PAY-LATE")
		licensing.issue_for_order(late)

		self.assertEqual(handover.handover(late), "handed_over")


class TestThePatchOnASiteWithoutTheFields(PlanCase):
	def test_the_patch_makes_the_fields_of_the_orders_before_it_writes_into_them(self):
		from fossdoc_shop.patches import monthly_payment_model as patch_

		order = self.new_server(seats=3)
		frappe.db.set_value("Hosted Domain", "tsth-acme", {"paid_until": None, "anchor_day": 0})
		frappe.db.commit()
		fields = (cart.PAID_UNTIL, cart.SEATS_AFTER, cart.ANCHOR_DAY)
		for field in fields:  # a site that was migrated before these fields existed
			name = frappe.db.get_value("Custom Field", {"dt": "Sales Order", "fieldname": field})
			if name:
				frappe.delete_doc("Custom Field", name, force=1, ignore_permissions=True)
			if frappe.db.has_column("Sales Order", field):
				frappe.db.sql_ddl(f"ALTER TABLE `tabSales Order` DROP COLUMN `{field}`")
		frappe.clear_cache(doctype="Sales Order")
		self.assertFalse(any(frappe.get_meta("Sales Order").has_field(f) for f in fields))
		self.addCleanup(cart.ensure_fields)

		patch_.execute()  # must not fail on the missing columns

		frappe.clear_cache(doctype="Sales Order")
		self.assertTrue(all(frappe.get_meta("Sales Order").has_field(f) for f in fields))
		self.assertTrue(all(frappe.db.has_column("Sales Order", f) for f in fields))
		self.assertIsNotNone(self.server()["paid_until"])
		self.assertIsNotNone(frappe.db.get_value("Sales Order", order, cart.PAID_UNTIL))


class TestTheTailOfTheChain(Chain):
	"""The chain is kept in the Hosted Domain row and planned under its lock only (review): no Sales Order row is locked."""

	def tail(self, name="tsth-acme"):
		return frappe.db.get_value(
			"Hosted Domain",
			name,
			["plan_order", "plan_seats", "plan_paid_until", "plan_anchor_day", "paid_until", "seats"],
			as_dict=True,
		)

	def test_each_planned_order_becomes_the_tail_and_the_applied_row_is_separate_until_the_run_ends(self):
		first_order = self.new_server(seats=3)
		renew = self.unpaid("renew", 3)
		self.pay_issue(renew, PAID + timedelta(days=3))

		tail = self.tail()
		self.assertEqual((tail["plan_order"], tail["plan_seats"]), (renew, 3))
		self.assertEqual(tail["plan_paid_until"], datetime(2026, 3, 31, 10, 30, 15))
		self.assertEqual(
			tail["paid_until"], datetime(2026, 2, 28, 10, 30, 15)
		)  # what the server runs has not moved
		self.assertNotEqual(first_order, renew)
		handover.handover(renew)
		handover.mark(renew, "done")
		tail = self.tail()
		self.assertEqual(tail["paid_until"], datetime(2026, 3, 31, 10, 30, 15))  # applied now
		self.assertEqual(tail["plan_order"], renew)  # and the tail was not touched by the run

	def test_a_run_that_ends_never_clobbers_the_tail_that_a_later_payment_planned(self):
		self.new_server(seats=3)
		first, second = self.unpaid("renew", 3), self.unpaid("renew", 3)
		self.pay_issue(first, PAID + timedelta(days=3))
		self.pay_issue(second, PAID + timedelta(days=4))
		handover.handover(first)

		handover.mark(first, "done")  # the earlier run ends after the later payment was planned

		tail = self.tail()
		self.assertEqual(
			(tail["plan_order"], tail["plan_paid_until"]), (second, datetime(2026, 4, 30, 10, 30, 15))
		)
		self.assertEqual(
			tail["paid_until"], datetime(2026, 3, 31, 10, 30, 15)
		)  # the applied row is the first one's

	def test_the_planning_read_is_one_statement_by_the_primary_key_of_the_server_row_and_no_other_row(self):
		self.new_server(seats=3, done=False)
		explain = frappe.db.sql("EXPLAIN " + plan.TAIL_SQL, ("tsth-acme",), as_dict=True)

		self.assertEqual(len(explain), 1)
		row = explain[0]
		self.assertEqual(
			(row["table"], row["type"], row["key"], str(row["rows"])),
			("tabHosted Domain", "const", "PRIMARY", "1"),
		)

	def test_a_run_that_ends_in_parallel_with_a_payment_of_the_same_server_neither_deadlocks_nor_loses_an_update(
		self,
	):
		import threading
		import time

		self.new_server(seats=3)
		first, second = self.unpaid("renew", 3), self.unpaid("renew", 3)
		self.pay_issue(first, PAID + timedelta(days=3))
		handover.handover(first)
		started = threading.Barrier(2)

		def result():  # the run of the first ends: Sales Order, then the server row
			started.wait(10)
			handover.apply_result(first, "done", 0)

		def payment():  # the second is paid: Sales Order, then the server row
			started.wait(10)
			licensing.issue_for_order(second, paid_at=PAID + timedelta(days=4))
			handover.on_paid(
				frappe._dict(reference_doctype="Sales Order", reference_name=second, name="PAY-2"),
				PAID + timedelta(days=4),
			)
			time.sleep(0.3)

		_results, errors = run_threads(frappe.local.site, [result, payment])

		self.assertEqual(errors, [])
		tail = self.tail()
		self.assertEqual(
			(tail["plan_order"], tail["plan_paid_until"]), (second, datetime(2026, 4, 30, 10, 30, 15))
		)
		self.assertEqual(
			tail["paid_until"], datetime(2026, 3, 31, 10, 30, 15)
		)  # the first one is applied, nothing was lost
		self.assertEqual(self.hosting_state(first), "done")
		self.assertEqual(self.hosting_state(second), "paid")

	def test_a_refused_order_gives_the_tail_back_to_the_one_before_it_or_to_the_applied_row(self):
		base = self.new_server(seats=3)
		first, second = self.unpaid("renew", 3), self.unpaid("renew", 3)
		self.pay_issue(first, PAID + timedelta(days=3))
		self.pay_issue(second, PAID + timedelta(days=4))

		for order in (first, second):
			frappe.db.set_value("Sales Order", order, cart.STATE, "handed_over")  # at the host
		self.assertTrue(handover.apply_result(second, "refused", 0, reason="x"))
		self.assertEqual(self.tail()["plan_order"], first)
		self.assertEqual(self.tail()["plan_paid_until"], datetime(2026, 3, 31, 10, 30, 15))
		self.assertTrue(handover.apply_result(first, "refused", 0, reason="x"))
		tail = self.tail()
		self.assertEqual(tail["plan_order"], base)  # the order that made the server: the applied state again
		self.assertEqual(tail["plan_paid_until"], datetime(2026, 2, 28, 10, 30, 15))
		third = self.unpaid("renew", 3)
		self.pay_issue(third, PAID + timedelta(days=9))
		self.assertEqual(
			self.kept(third)[cart.PAID_UNTIL], datetime(2026, 3, 31, 10, 30, 15)
		)  # from the applied row again

	def test_a_read_only_render_of_an_old_order_takes_no_lock_and_writes_nothing(self):
		from unittest.mock import patch

		order = self.new_server(seats=3, done=False)
		frappe.db.set_value(
			"Sales Order", order, {cart.PAID_UNTIL: None, cart.SEATS_AFTER: 0}
		)  # an order of before: no plan
		frappe.db.set_value("Sales Order", order, cart.PAID_AT, None)
		before = frappe.db.get_value("Sales Order", order, [cart.PAID_AT, cart.PAID_UNTIL])

		with patch.object(plan, "read_tail", side_effect=AssertionError("a lock was taken")):
			info = licensing.license_info(
				frappe._dict(reference_doctype="Sales Order", reference_name=order, get=lambda *a: None)
			)

		self.assertTrue(info["issued"])
		self.assertEqual(info["lines"], ["Користувачів: 3"] if frappe.local.lang == "uk" else info["lines"])
		self.assertEqual(frappe.db.get_value("Sales Order", order, [cart.PAID_AT, cart.PAID_UNTIL]), before)


class ThreePayments(Chain):
	def three(self):
		self.new_server(seats=3)
		a, b, c = self.unpaid("renew", 3), self.unpaid("renew", 3), self.unpaid("renew", 3)
		self.pay_issue(a, PAID + timedelta(days=3))
		self.pay_issue(b, PAID + timedelta(days=4))
		self.pay_issue(c, PAID + timedelta(days=5))
		return a, b, c

	def tail(self):
		return frappe.db.get_value("Hosted Domain", "tsth-acme", "plan_order")


class TestTheMiddleOfAChain(ThreePayments):
	"""A payment in the middle of a chain is not given up (review): the owner refuses from the end, and the host's refusal holds."""

	def test_the_owner_refuses_from_the_end_of_the_chain_and_the_tail_goes_back_one_step_each_time(self):
		use_language(self, "uk")
		a, b, c = self.three()
		for order in (a, b, c):
			frappe.db.set_value("Sales Order", order, cart.STATE, "failed")

		for early in (a, b):  # C was planned after both, B after A: neither can be refused yet
			with self.assertRaises(frappe.ValidationError) as caught:
				handover.mark(early, "refused", "x")
			self.assertIn("Спочатку відхиліть пізніші", str(caught.exception))
			self.assertEqual(self.hosting_state(early), "failed")
		self.assertEqual(self.tail(), c)

		self.assertTrue(handover.mark(c, "refused", "x"))
		self.assertEqual(self.tail(), b)
		self.assertTrue(handover.mark(b, "refused", "x"))
		self.assertEqual(self.tail(), a)
		self.assertTrue(handover.mark(a, "refused", "x"))
		self.assertEqual(
			self.tail(), frappe.db.get_value("Hosted Domain", "tsth-acme", "first_order")
		)  # the order that made it

	def test_a_payment_planned_between_the_plan_and_the_refusal_of_an_earlier_one_is_covered(self):
		a, b, c = self.three()  # C was planned after A's plan and before anyone refused A
		frappe.db.set_value("Sales Order", a, cart.STATE, "handed_over")

		with self.assertRaises(frappe.ValidationError):
			handover.mark(a, "refused", "x")

		self.assertTrue(plan.has_later(a))
		self.assertTrue(plan.has_later(b))
		self.assertFalse(plan.has_later(c))
		self.assertEqual(self.hosting_state(a), "handed_over")

	def test_a_refusal_of_the_host_in_the_middle_holds_the_later_ones_and_none_of_them_runs(self):
		a, b, c = self.three()
		self.assertEqual(handover.handover(a), "handed_over")

		self.assertTrue(
			handover.apply_result(a, "refused", 0, reason="host_refused")
		)  # the host, not the owner

		self.assertEqual(self.hosting_state(a), "failed")  # held, not given up
		self.assertEqual(frappe.db.get_value("Sales Order", a, cart.NOTE), "host_refused")
		self.assertEqual(self.tail(), c)  # the later plans stand
		self.assertEqual(handover.handover(b), "waiting")
		self.assertEqual(frappe.db.get_value("Sales Order", b, cart.NOTE), "waits_for_earlier")
		self.assertEqual(handover.handover(c), "waiting")
		self.assertEqual(
			self.server()["paid_until"], datetime(2026, 2, 28, 10, 30, 15)
		)  # nothing was applied
		# the owner sends A again, then the others go in order
		self.assertTrue(handover.requeue(a))
		self.assertEqual(handover.handover(a), "handed_over")

	def test_a_refusal_of_the_host_at_the_end_is_a_refusal_and_rolls_the_tail_back(self):
		a, b, _c = self.three()
		for order in (a, b):
			frappe.db.set_value("Sales Order", order, cart.STATE, "handed_over")
		frappe.db.set_value("Sales Order", _c, cart.STATE, "handed_over")

		self.assertTrue(handover.apply_result(_c, "refused", 0, reason="host_refused"))

		self.assertEqual(self.hosting_state(_c), "refused")
		self.assertEqual(self.tail(), b)


class TestTheTailAfterAnOlderBuild(Chain):
	def test_a_server_with_a_planned_unfinished_order_gets_its_tail_from_the_patch_and_the_next_renewal_does_not_repeat_it(
		self,
	):
		from fossdoc_shop.patches import monthly_payment_model as patch_

		self.new_server(seats=3)
		first, second = self.unpaid("renew", 3), self.unpaid("renew", 3)  # both made before the first is paid
		self.pay_issue(first, PAID + timedelta(days=3))  # planned and not finished
		frappe.db.set_value(  # the build before the tail: no tail was written
			"Hosted Domain",
			"tsth-acme",
			{"plan_order": None, "plan_seats": 0, "plan_paid_until": None, "plan_paid_at": None},
		)

		patch_.execute()
		patch_.execute()

		row = frappe.db.get_value(
			"Hosted Domain", "tsth-acme", ["plan_order", "plan_seats", "plan_paid_until"], as_dict=True
		)
		self.assertEqual((row["plan_order"], row["plan_seats"]), (first, 3))
		self.assertEqual(row["plan_paid_until"], datetime(2026, 3, 31, 10, 30, 15))
		self.pay_issue(second, PAID + timedelta(days=4))
		self.assertEqual(
			self.kept(second)[cart.PAID_UNTIL], datetime(2026, 4, 30, 10, 30, 15)
		)  # not the month of the first again

	def test_a_server_with_only_finished_orders_keeps_no_tail(self):
		from fossdoc_shop.patches import monthly_payment_model as patch_

		self.new_server(seats=3)  # done
		renew = self.follow_up("renew", 3, PAID + timedelta(days=3))
		self.finish(renew)
		frappe.db.set_value(
			"Hosted Domain", "tsth-acme", {"plan_order": None, "plan_seats": 0, "plan_paid_until": None}
		)

		patch_.execute()

		self.assertFalse(frappe.db.get_value("Hosted Domain", "tsth-acme", "plan_order"))

	def test_the_tail_only_moves_forward_when_a_plan_is_kept_again(self):
		self.new_server(seats=3)
		first, second = self.unpaid("renew", 3), self.unpaid("renew", 3)
		self.pay_issue(first, PAID + timedelta(days=3))
		self.pay_issue(second, PAID + timedelta(days=4))

		plan.keep(
			first, plan.Plan(plan.RENEW, 3, datetime(2026, 3, 31, 10, 30, 15), anchor=31)
		)  # an older plan again

		self.assertEqual(frappe.db.get_value("Hosted Domain", "tsth-acme", "plan_order"), second)


class TestTheStatementsAreParsedNotGrepped(HostedCase):
	def test_every_statement_that_plans_is_checked_whatever_its_lines_and_every_file_that_plans_is_covered(
		self,
	):
		import ast
		from pathlib import Path

		root = Path(frappe.get_app_path("fossdoc_shop")) / "hosting"
		seen = 0
		for path in sorted(root.glob("*.py")):
			tree = ast.parse(path.read_text(encoding="utf-8"))
			for node in ast.walk(tree):
				if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
					continue
				text = " ".join(node.value.split())  # one statement, however many lines the source gave it
				if "UPDATE `tabHosted Domain`" in text and "WHERE" in text:
					seen += 1
					self.assertRegex(text.split("WHERE", 1)[1], r"^\s*name = ", f"{path.name}: {text[:80]}")
				if path.name == "plan.py" and "`tabSales Order`" in text:
					self.assertNotIn("FOR UPDATE", text, f"{path.name}: a locking read of orders")
					self.assertNotIn("LOCK IN SHARE MODE", text)
		self.assertGreaterEqual(seen, 4)  # the statements of plan.py and servers.py were found


class TestTheOwnerRefusesFromTheEndOfAChainThatWaits(ThreePayments):
	def test_the_later_payments_that_wait_in_paid_can_be_refused_from_the_end_and_the_earlier_one_after_them(
		self,
	):
		a, b, c = self.three()  # all three are `paid`: B and C wait behind A
		self.assertEqual({self.hosting_state(o) for o in (a, b, c)}, {"paid"})

		with self.assertRaises(frappe.ValidationError):
			handover.mark(a, "refused", "x")  # A has later ones
		self.assertTrue(handover.mark(c, "refused", "x"))  # C waits in paid and is the end
		self.assertEqual((self.hosting_state(c), self.tail()), ("refused", b))
		self.assertTrue(handover.mark(b, "refused", "x"))
		self.assertEqual((self.hosting_state(b), self.tail()), ("refused", a))
		self.assertTrue(handover.mark(a, "refused", "x"))
		self.assertEqual(self.hosting_state(a), "refused")

	def test_a_new_server_that_waits_in_paid_is_not_refused_by_this_way(self):
		order = self.make_order("tsth-new1", items=((RENTAL, 3),))
		self.pay(order)

		self.assertFalse(
			handover.mark(order, "refused", "x")
		)  # as before: only an order that was handed over

	def test_a_later_payment_that_was_planned_after_the_check_stops_the_refusal_and_nothing_is_changed(self):
		a, _b, _c = self.three()
		frappe.db.commit()
		with (
			patch.object(
				plan, "has_later", lambda order: False
			),  # the check of `mark` saw none: it came after
			self.assertRaises(frappe.ValidationError),
		):
			handover.mark(a, "refused", "x")

		self.assertEqual(self.hosting_state(a), "paid")  # the transaction was rolled back
		self.assertEqual(self.tail(), _c)

	def test_a_refusal_of_the_host_without_a_reason_is_held_with_the_default_reason_and_the_guide_says_what_to_do(
		self,
	):
		a, _b, _c = self.three()
		self.assertEqual(handover.handover(a), "handed_over")

		self.assertTrue(handover.apply_result(a, "refused", 0))

		self.assertEqual(frappe.db.get_value("Sales Order", a, cart.NOTE), "refused_mid_chain")
		self.assertEqual(self.hosting_state(a), "failed")
		from fossdoc_shop.hosting import package

		guide = dict(package.RESULT_GUIDE)["refused"]
		self.assertIn("held as failed", guide)
		self.assertIn("host_refused", guide)
		self.assertIn("Hand over again", guide)
