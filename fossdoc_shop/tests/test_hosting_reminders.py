"""The payment reminders (hosting/reminders.py): the schedule, the one open renewal order, the letters, the fee of a late payment
(one row, its quantity is the number of fees, at most 10), the final warning, and the locks that keep a press of Pay and the job
from each other. The days are shifted with `as_of` (the real clock is never touched); the mail is captured, never sent.
"""

import time
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import frappe

from fossdoc_shop import overrides, payment_state
from fossdoc_shop.hosting import api, cart, plan, reminders, servers, state, store
from fossdoc_shop.setup import ensure_late_fee_item, ensure_reminder_mails
from fossdoc_shop.templates.pages.order import is_closed_renewal, unpaid_amount
from fossdoc_shop.tests.hosting_case import ADMIN, RENTAL, run_threads
from fossdoc_shop.tests.seed import seed_settings
from fossdoc_shop.tests.test_hosting_topup import TopupCase

TO = "reminders-test@example.org"
UAH = {
	"currency": "UAH",
	"conversion_rate": 1,
	"selling_price_list": "Test UAH List",
	"price_list_currency": "UAH",
	"plc_conversion_rate": 1,
}
D = date.fromisoformat
FISCAL = "2027-06-30"  # a day of the fiscal year that the orders of these tests are dated in


class TestSchedule(TopupCase):
	"""`next_letter` and `dates_of` are plain functions of days."""

	def test_the_dates_of_a_server_follow_its_paid_until_and_its_anchor(self):
		row = frappe._dict(paid_until=datetime(2027, 1, 30, 12), anchor_day=30)
		self.assertEqual(reminders.dates_of(row), (D("2027-01-23"), D("2027-03-25"), D("2027-03-30")))
		row = frappe._dict(paid_until=datetime(2027, 1, 2, 12), anchor_day=2)
		self.assertEqual(reminders.dates_of(row), (D("2026-12-26"), D("2027-02-25"), D("2027-03-02")))
		row = frappe._dict(
			paid_until=datetime(2027, 1, 31, 12), anchor_day=31
		)  # a short month ends on its last day
		self.assertEqual(reminders.dates_of(row), (D("2027-01-24"), D("2027-03-26"), D("2027-03-31")))
		row = frappe._dict(
			paid_until=datetime(2026, 12, 31, 12), anchor_day=0
		)  # no anchor: the day of the date
		self.assertEqual(reminders.dates_of(row)[2], D("2027-02-28"))

	def test_the_dates_are_the_days_of_the_site_not_of_utc(self):
		self.site_zone = "Europe/Kyiv"
		row = frappe._dict(paid_until=datetime(2027, 1, 29, 23, 0), anchor_day=0)  # 01:00 of the 30th in Kyiv
		self.assertEqual(reminders.fee_boundary(row), D("2027-01-30"))
		self.assertEqual(reminders.dates_of(row), (D("2027-01-23"), D("2027-03-25"), D("2027-03-30")))

	def test_which_letter_comes_on_which_day(self):
		first, final, delete = D("2027-01-23"), D("2027-03-25"), D("2027-03-30")

		def letter(today, count=0, last=None):
			return reminders.next_letter(D(today), first, final, delete, count, last and D(last))

		self.assertIsNone(letter("2027-01-22"))
		self.assertEqual(letter("2027-01-23"), "regular")
		self.assertEqual(letter("2027-01-30"), "regular")  # the first letter is made late: still the first
		self.assertIsNone(letter("2027-01-25", 1, "2027-01-23"))
		self.assertIsNone(letter("2027-01-25", 1, "2027-01-23"))
		self.assertEqual(letter("2027-01-26", 1, "2027-01-23"), "regular")
		self.assertEqual(
			letter("2027-02-01", 2, "2027-01-29"), "regular"
		)  # from the LAST sent one: no burst after a gap
		self.assertIsNone(letter("2027-02-02", 3, "2027-02-01"))
		self.assertEqual(letter("2027-03-21", 20, "2027-03-18"), "regular")
		self.assertIsNone(letter("2027-03-24", 20, "2027-03-21"))  # the last regular day is final - 3
		self.assertEqual(letter("2027-03-25", 20, "2027-03-21"), "final")
		self.assertEqual(
			letter("2027-03-27", 20, "2027-03-21"), "final"
		)  # a missed day: the final goes when the job is back
		self.assertEqual(letter("2027-03-25"), "final")  # also the very first letter of an order
		self.assertIsNone(letter("2027-03-26", 21, "2027-03-25"))  # once
		self.assertIsNone(letter("2027-03-31", 20, "2027-03-21"))  # nothing after the deletion
		self.assertIsNone(letter("2027-03-31"))


class ReminderCase(TopupCase):
	"""A server `tsth-acme` of 3 seats at 100 UAH a seat, paid until a day that a test names."""

	def setUp(self):
		super().setUp()
		self.site_zone = (
			frappe.utils.get_system_timezone()
		)  # `creation` of an order is the clock of the system zone
		seed_settings()
		if not frappe.db.exists("Price List", UAH["selling_price_list"]):
			frappe.get_doc(
				{
					"doctype": "Price List",
					"price_list_name": UAH["selling_price_list"],
					"currency": "UAH",
					"selling": 1,
				}
			).insert(ignore_permissions=True)
		if not frappe.db.exists(
			"Fiscal Year", {"year_start_date": ["<=", FISCAL], "year_end_date": [">=", FISCAL]}
		):
			# the letters of the tests are dated in 2027; a fresh site has only the year of its setup
			frappe.get_doc(
				{
					"doctype": "Fiscal Year",
					"year": FISCAL[:4],
					"year_start_date": f"{FISCAL[:4]}-01-01",
					"year_end_date": f"{FISCAL[:4]}-12-31",
				}
			).insert(ignore_permissions=True)
		ensure_late_fee_item()
		ensure_reminder_mails(overwrite=True)  # the texts of the app, not what an earlier test run left
		self.configure(payment_reminders_enabled=1)
		self.sent = []
		for patcher in (
			patch.object(frappe, "sendmail", lambda **kw: self.sent.append(kw)),
			patch.object(servers, "price", lambda: (100.0, "UAH")),
		):
			patcher.start()
			self.addCleanup(patcher.stop)
		self.addCleanup(frappe.set_user, "Administrator")

	def server_paid_until(self, until="2027-01-30", name="tsth-acme", seats=3, **fields):
		"""A server that is done and paid until `until` (the day of the anchor)."""
		self.deployed(name, seats=seats, **UAH, **fields)
		day = D(until)
		frappe.db.set_value(
			"Hosted Domain",
			name,
			{"paid_until": datetime(day.year, day.month, day.day, 12), "anchor_day": day.day},
		)
		frappe.db.commit()
		return name

	def go(self, day, name="tsth-acme", **kw):
		return reminders.run(as_of=day, only=name, mail_to=TO, **kw)

	def open_order(self, name="tsth-acme"):
		return servers.open_renewal(name)

	def fee_qty(self, order):
		return int(
			sum(
				frappe.get_all(
					"Sales Order Item",
					filters={"parent": order, "item_code": cart.LATE_FEE_ITEM},
					pluck="qty",
				)
			)
		)

	def to_pay(self, order):
		return unpaid_amount(frappe.get_doc("Sales Order", order))

	def count(self, order):
		return frappe.db.get_value("Sales Order", order, cart.REMIND_COUNT)

	def series(self, name, until, first, last):
		"""Run every day from `first` to `last`; return [(day, letters so far, fee qty)] of the days with a letter, and the order."""
		out, order, seen = [], None, 0
		day = D(first)
		while day <= D(last):
			self.go(day.isoformat(), name)
			order = self.open_order(name) or order
			count = self.count(order) if order else 0
			if count != seen:
				out.append((day.isoformat(), count, self.fee_qty(order)))
				seen = count
			day += timedelta(days=1)
		return out, order


class TestTheOpenOrder(ReminderCase):
	def test_nothing_is_made_before_the_first_day_and_one_order_with_one_letter_on_it(self):
		self.server_paid_until("2027-01-30")

		report = self.go("2027-01-22")
		self.assertEqual((report["orders"], report["letters"], self.sent), (0, 0, []))
		self.assertIsNone(self.open_order())

		report = self.go("2027-01-23")
		order = self.open_order()
		self.assertEqual((report["orders"], report["letters"], report["errors"]), (1, 1, 0))
		self.assertEqual(len(self.sent), 1)
		self.assertEqual(self.count(order), 1)
		self.assertEqual(self.to_pay(order), 300)

	def test_a_second_run_of_the_same_day_makes_no_second_letter_and_no_second_order(self):
		self.server_paid_until("2027-01-30")
		self.go("2027-01-23")
		order = self.open_order()

		for _ in range(3):
			self.go("2027-01-23")
		self.go("2027-01-24")
		self.go("2027-01-25")

		self.assertEqual((len(self.sent), self.count(order)), (1, 1))
		self.assertEqual(
			frappe.db.count("Sales Order", {"hosting_subdomain": "tsth-acme", "docstatus": 1}), 1
		)

	def test_the_order_is_the_one_that_the_cart_makes_for_a_renewal(self):
		self.server_paid_until("2027-01-30")
		by_cart = frappe.get_doc("Sales Order", self.topup("tsth-acme", kind="renew", **UAH))
		by_cart.items[0].rate = 100
		by_cart.save()
		by_cart.submit()
		frappe.db.set_value(
			"Sales Order", by_cart.name, "status", "Closed"
		)  # out of the way: the job makes its own
		frappe.db.commit()
		self.go("2027-01-23")
		made = frappe.get_doc("Sales Order", self.open_order())

		self.assertNotEqual(made.name, by_cart.name)
		for field in ("grand_total", "currency", "order_type", "customer", "contact_email", *cart.FIELDS):
			self.assertEqual(made.get(field) or "", by_cart.get(field) or "", field)
		self.assertEqual(
			[r.get("account_head") for r in made.taxes], [r.get("account_head") for r in by_cart.taxes]
		)
		self.assertEqual(made.docstatus, 1)
		self.assertEqual([(r.item_code, r.qty, r.rate) for r in made.items], [(RENTAL, 3, 100)])
		paid_at = datetime(2027, 1, 24, 12)
		self.assertEqual(
			plan.compute(made, paid_at, write=False), plan.compute(by_cart, paid_at, write=False)
		)

	def test_the_letter_goes_to_the_test_address_alone_in_the_language_of_the_order(self):
		self.server_paid_until("2027-01-30", language="ru")
		self.go("2027-01-23")

		(mail,) = self.sent
		self.assertEqual(mail["recipients"], [TO])
		self.assertIsNone(mail["cc"])
		self.assertTrue(mail["subject"].startswith(f"[TEST {self.open_order()}] "))
		self.assertIn("Напоминание об оплате сервера", mail["subject"])
		self.assertIn("К оплате", mail["message"])
		self.assertIn("https://tsth-acme.fossdoc.com", mail["message"])
		self.assertIn(f"/orders/{self.open_order()}", mail["message"])
		self.assertNotIn("200", mail["message"])  # no fee, no word of a fee

	def test_a_server_that_is_not_ours_to_remind_gets_nothing(self):
		self.server_paid_until("2027-01-30")
		frappe.db.set_value(
			"Hosted Domain", "tsth-acme", "topup_order", "SAL-ORD-0"
		)  # a paid order is on its way
		frappe.db.commit()
		self.assertEqual(self.go("2027-01-23")["letters"], 0)
		frappe.db.set_value("Hosted Domain", "tsth-acme", "topup_order", None)
		frappe.db.set_value("Hosted Domain", "tsth-acme", "seats", 0)
		frappe.db.commit()
		with self.assertRaises(ValueError):  # a name that is not a server is an error, not an empty run
			self.go("2027-01-23", "tsth-none")
		self.assertEqual((len(self.sent), self.open_order()), (0, None))

	def test_a_closed_or_held_order_is_not_the_open_one_and_a_new_one_is_made(self):
		self.server_paid_until("2027-01-30")
		self.go("2027-01-23")
		old = self.open_order()
		frappe.db.set_value("Sales Order", old, "status", "On Hold")
		frappe.db.commit()
		self.assertIsNone(self.open_order())

		self.go("2027-01-26")

		new = self.open_order()
		self.assertNotEqual(new, old)
		self.assertEqual(
			self.count(new), 1
		)  # the count is the count of an order: a new order starts with its first letter
		self.assertEqual(self.fee_qty(old), 0)


class TestTheFee(ReminderCase):
	def test_no_fee_on_the_letters_up_to_the_day_and_on_the_first_letter_of_an_order(self):
		self.server_paid_until("2027-01-30")
		self.go("2027-01-23")
		order = self.open_order()
		self.go("2027-01-26")
		self.go("2027-01-29")
		self.go("2027-01-30")  # the day itself: the cadence is not yet over, no letter

		self.assertEqual(self.count(order), 3)
		self.assertEqual((self.fee_qty(order), self.to_pay(order)), (0, 300))

	def test_the_first_letter_dated_after_the_day_adds_one_fee_row_of_200(self):
		self.server_paid_until("2027-01-30")
		self.series("tsth-acme", "", "2027-01-23", "2027-01-30")
		order = self.open_order()

		report = self.go("2027-02-02")  # a day late: the cadence counts from the last sent letter

		self.assertEqual((report["fees"], report["fee_errors"]), (1, 0))
		rows = frappe.get_all(
			"Sales Order Item",
			filters={"parent": order, "item_code": cart.LATE_FEE_ITEM},
			fields=["qty", "rate", "amount"],
		)
		self.assertEqual([(r.qty, r.rate, r.amount) for r in rows], [(1, 200, 200)])
		self.assertEqual(self.to_pay(order), 500)
		self.assertEqual(frappe.db.get_value("Sales Order", order, "grand_total"), 500)
		self.assertIn("200", self.sent[-1]["message"])  # the letter names the fee, read from the saved order
		self.assertIn(
			"200\u00a0грн", self.sent[-1]["message"]
		)  # money as the other letters of the shop print it
		self.assertNotIn("UAH", self.sent[-1]["message"])

	def test_the_fee_does_not_touch_the_plan_the_licence_or_the_state_of_the_order(self):
		from fossdoc_shop import licensing

		self.server_paid_until("2027-01-30")
		self.series("tsth-acme", "", "2027-01-23", "2027-02-04")
		order = self.open_order()
		doc = frappe.get_doc("Sales Order", order)

		self.assertEqual(self.fee_qty(order), 2)
		self.assertEqual((plan.rental_qty(doc), servers.seats_of(order)), (3, 3))
		self.assertEqual(licensing.foreign_rental_codes(cart.codes_of(doc)), [])
		self.assertEqual(
			(doc.get(cart.STATE) or "", doc.get(cart.KIND), doc.get(cart.ACTION)),
			("", "renew", "update-licence"),
		)
		self.assertEqual(
			plan.compute(doc, datetime(2027, 2, 5, 12), write=False),
			plan.compute(doc, datetime(2027, 2, 5, 12), write=False),
		)

	def test_the_fee_row_is_translated_on_the_order_page_and_in_the_receipt(self):
		from fossdoc_shop.hosting import status
		from fossdoc_shop.tests.seed import use_language

		self.server_paid_until("2027-01-30")
		self.series("tsth-acme", "", "2027-01-23", "2027-02-01")
		row = next(
			r
			for r in frappe.get_doc("Sales Order", self.open_order()).items
			if r.item_code == cart.LATE_FEE_ITEM
		)

		use_language(self, "ru")
		self.assertEqual(status.item_title(row), "Надбавка за просроченную оплату")
		self.assertEqual(frappe._(row.item_name), "Надбавка за просроченную оплату")
		use_language(self, "en")
		self.assertEqual(status.item_title(row), "Late payment fee")

	def test_the_boundary_is_one_function(self):
		self.server_paid_until("2027-01-30")
		self.series("tsth-acme", "", "2027-01-23", "2027-02-04")
		order = self.open_order()
		self.assertEqual(self.fee_qty(order), 2)

		with patch.object(reminders, "fee_boundary", lambda row: D("2027-02-20")):
			self.go("2027-02-07")
		self.assertEqual(self.fee_qty(order), 2)  # not late by this boundary: no fee on the 5th letter

	def test_the_fee_row_works_with_and_without_multiple_items_of_one_code(self):
		for allowed in (0, 1):
			with self.subTest(allow_multiple_items=allowed):
				self.clean()
				frappe.db.set_single_value("Selling Settings", "allow_multiple_items", allowed)
				self.addCleanup(frappe.db.set_single_value, "Selling Settings", "allow_multiple_items", 0)
				name = f"tsth-m{allowed}"
				self.server_paid_until("2027-01-30", name)
				_out, order = self.series(name, "", "2027-01-23", "2027-02-07")
				self.assertEqual((self.fee_qty(order), self.to_pay(order)), (3, 900))
				self.assertEqual(
					frappe.db.count("Sales Order Item", {"parent": order, "item_code": cart.LATE_FEE_ITEM}), 1
				)

	def test_a_fee_that_fails_is_logged_and_the_letter_goes_on_without_it(self):
		self.server_paid_until("2027-01-30")
		self.series("tsth-acme", "", "2027-01-23", "2027-01-30")
		order = self.open_order()
		before = len(self.sent)

		with patch(
			"erpnext.controllers.accounts_controller.update_child_qty_rate",
			side_effect=RuntimeError("credit limit"),
		):
			report = self.go("2027-02-02")

		self.assertEqual(
			(report["fee_errors"], report["fees"], report["letters"], report["errors"]), (1, 0, 1, 0)
		)
		self.assertEqual(len(self.sent), before + 1)
		self.assertEqual((self.count(order), self.fee_qty(order), self.to_pay(order)), (4, 0, 300))
		self.assertNotIn("200", self.sent[-1]["message"])  # the letter never claims a fee that is not there
		self.assertTrue(
			frappe.db.exists("Error Log", {"reference_name": order, "error": ["like", "%credit limit%"]})
		)

	def test_a_fee_whose_sum_is_not_exactly_200_is_rolled_back_and_counted(self):
		self.server_paid_until("2027-01-30")
		self.series("tsth-acme", "", "2027-01-23", "2027-01-30")
		order = self.open_order()

		real, answers = reminders.unpaid_amount, [300, 301]  # before and after: the fee would add 1
		with patch.object(reminders, "unpaid_amount", lambda doc: answers.pop(0) if answers else real(doc)):
			report = self.go("2027-02-02")

		self.assertEqual((report["fee_errors"], report["letters"]), (1, 1))
		self.assertEqual((self.fee_qty(order), self.to_pay(order)), (0, 300))

	def test_an_order_with_a_payment_booked_gets_no_fee_and_the_letters_go_on(self):
		self.server_paid_until("2027-01-30")
		self.series("tsth-acme", "", "2027-01-23", "2027-01-30")
		order = self.open_order()
		frappe.db.set_value(
			"Sales Order", order, "advance_paid", 50
		)  # a manual Payment Entry of a bank transfer
		frappe.db.commit()

		self.go("2027-02-02")
		self.go("2027-02-05")

		self.assertEqual((self.count(order), self.fee_qty(order)), (5, 0))

	def test_a_payment_in_progress_gets_no_fee_this_time_and_it_is_not_made_up(self):
		self.server_paid_until("2027-01-30")
		self.series("tsth-acme", "", "2027-01-23", "2027-01-30")
		order = self.open_order()
		for answer in (
			{"state": payment_state.PROCESSING, "request": "PR-1", "irequest": None, "recent": True},
			{"state": payment_state.CONTINUE, "request": "PR-1", "irequest": "IR-1", "recent": False},
			{"state": payment_state.CONTINUE, "request": "PR-1", "irequest": None, "recent": True},
		):
			with self.subTest(state=answer["state"], page=bool(answer["irequest"])):
				with patch.object(payment_state, "state_of", return_value=answer):
					self.go(self.next_day(order))
				self.assertEqual((self.fee_qty(order), self.to_pay(order)), (0, 300))
		self.go(self.next_day(order))  # the payment is over: the fee of THIS letter only
		self.assertEqual(self.fee_qty(order), 1)

	def next_day(self, order):
		last = frappe.db.get_value("Sales Order", order, cart.REMIND_AT)
		return (plan.local(last).date() + timedelta(days=3)).isoformat()

	def test_an_abandoned_open_request_is_cancelled_so_that_the_fee_can_be_added(self):
		self.server_paid_until("2027-01-30")
		self.series("tsth-acme", "", "2027-01-23", "2027-01-30")
		order = self.open_order()
		cancelled = []
		old = {"state": payment_state.CONTINUE, "request": "PR-OLD", "irequest": None, "recent": False}

		class Request:
			def cancel(self):
				cancelled.append("PR-OLD")

		real = frappe.get_doc
		with (
			patch.object(payment_state, "state_of", return_value=old),
			patch.object(
				frappe,
				"get_doc",
				lambda *a, **kw: Request() if a[:2] == ("Payment Request", "PR-OLD") else real(*a, **kw),
			),
		):
			self.go(self.next_day(order))

		self.assertEqual((cancelled, self.fee_qty(order)), (["PR-OLD"], 1))

	def test_a_paid_order_or_an_order_in_a_hold_is_never_charged(self):
		self.server_paid_until("2027-01-30")
		self.series("tsth-acme", "", "2027-01-23", "2027-01-30")
		order = self.open_order()
		doc = frappe.get_doc("Sales Order", order)
		self.assertTrue(reminders.fee_allowed(doc))
		for field, value in (("hosting_state", "paid"), ("status", "Closed"), ("currency", "USD")):
			with self.subTest(field=field):
				changed = frappe.get_doc("Sales Order", order)
				changed.set(field, value)
				self.assertFalse(reminders.fee_allowed(changed))


class TestTheCap(ReminderCase):
	def test_after_the_tenth_fee_the_letters_go_on_and_the_sum_stops(self):
		self.server_paid_until("2027-01-30")
		out, order = self.series("tsth-acme", "", "2027-01-23", "2027-03-05")

		self.assertEqual(self.fee_qty(order), 10)
		self.assertEqual(self.to_pay(order), 300 + 10 * 200)
		self.assertGreater(self.count(order), 13)  # the letters after the cap were sent
		self.assertEqual(out[-1][2], 10)

	def test_the_cap_is_a_constant_next_to_the_fee(self):
		self.assertEqual((reminders.LATE_FEE, reminders.MAX_FEES), (200, 10))


class TestTheWholeSeries(ReminderCase):
	"""The two QA servers of the plan, day by day: the days of the letters, the fees, the final letter."""

	def test_corpqa_paid_until_30_january(self):
		self.server_paid_until("2027-01-30")

		out, order = self.series("tsth-acme", "", "2027-01-20", "2027-04-02")

		days = [day for day, _n, _fees in out]
		expected = ["2027-01-23", "2027-01-26", "2027-01-29"]
		expected += [
			(D("2027-02-01") + timedelta(days=3 * i)).isoformat() for i in range(10)
		]  # 02-01 ... 02-28
		expected += [
			(D("2027-03-03") + timedelta(days=3 * i)).isoformat() for i in range(7)
		]  # 03-03 ... 03-21
		expected += ["2027-03-25"]
		self.assertEqual(days, expected)
		self.assertEqual(len(out), 21)
		fees = [fees for _day, _n, fees in out]
		self.assertEqual(fees, [0, 0, 0, *range(1, 11), *([10] * 8)])
		self.assertEqual((out[12][0], out[12][2]), ("2027-02-28", 10))  # F10 on the day the licence ends
		self.assertEqual(self.to_pay(order), 2300)
		self.assertEqual(len(self.sent), 21)
		self.assertEqual(self.go("2027-04-02")["letters"], 0)  # nothing after the deletion day

	def test_qacycle2_paid_until_2_january(self):
		self.server_paid_until("2027-01-02")

		out, order = self.series("tsth-acme", "", "2026-12-20", "2027-03-05")

		days = [day for day, _n, _fees in out]
		expected = [
			(D("2026-12-26") + timedelta(days=3 * i)).isoformat() for i in range(20)
		]  # ... 2027-02-21
		expected += ["2027-02-25"]
		self.assertEqual(days, expected)
		fees = {day: fee for day, _n, fee in out}
		self.assertEqual(
			(fees["2027-01-01"], fees["2027-01-04"], fees["2027-01-31"], fees["2027-02-25"]), (0, 1, 10, 10)
		)
		self.assertEqual((len(out), self.fee_qty(order)), (21, 10))
		self.assertEqual(self.to_pay(order), 2300)

	def test_the_final_letter_names_the_deletion_day_and_is_copied_to_the_owner_only_outside_a_test(self):
		self.server_paid_until("2027-01-30")
		self.go("2027-03-25")  # the first letter of an order that is made so late is the final one: no fee
		order = self.open_order()
		(test_mail,) = self.sent

		self.assertEqual((self.fee_qty(order), test_mail["cc"]), (0, None))
		self.assertIn("[tsth-acme.fossdoc.com]", test_mail["subject"])
		self.assertIn("30.03.2027", test_mail["message"])
		self.assertIn("експортуйте", test_mail["message"])

		# the same letter outside a test run goes to the customer with the copy to the owner
		frappe.db.set_value("Sales Order", order, {cart.REMIND_COUNT: 0, cart.REMIND_AT: None})
		frappe.db.commit()
		self.sent.clear()
		with patch.object(reminders, "clock", lambda as_of=None: datetime(2027, 3, 25, 12)):
			reminders.run()
		(mail,) = self.sent
		self.assertEqual(mail["recipients"], [ADMIN])
		self.assertEqual(mail["cc"], [store.default_of("failure_mail")])
		self.assertNotIn("[TEST", mail["subject"])
		frappe.db.set_single_value("Hosting Settings", "failure_mail", "")  # saved empty: the copy still goes
		frappe.db.commit()
		frappe.clear_cache(doctype="Hosting Settings")
		frappe.db.set_value("Sales Order", order, {cart.REMIND_COUNT: 0, cart.REMIND_AT: None})
		frappe.db.commit()
		self.sent.clear()
		with patch.object(reminders, "clock", lambda as_of=None: datetime(2027, 3, 25, 12)):
			reminders.run()
		self.assertEqual(self.sent[0]["cc"], [store.default_of("failure_mail")])

	def test_a_late_payer_gets_a_new_order_a_first_letter_without_a_fee_and_the_fee_on_the_second(self):
		self.server_paid_until("2027-01-30")
		self.series("tsth-acme", "", "2027-01-23", "2027-03-18")
		old = self.open_order()
		# the payment of that order, 50 days late: the end moves one month (to 28 February), still in the past
		frappe.db.set_value(
			"Sales Order", old, {"hosting_state": "done", cart.PAID_AT: state.utcnow() - timedelta(days=1)}
		)
		frappe.db.set_value("Hosted Domain", "tsth-acme", "paid_until", datetime(2027, 2, 28, 12))
		frappe.db.commit()

		self.go("2027-03-22")
		new = self.open_order()
		self.assertNotEqual(new, old)
		self.assertEqual((self.count(new), self.fee_qty(new), self.to_pay(new)), (1, 0, 300))
		self.go("2027-03-25")
		self.assertEqual((self.count(new), self.fee_qty(new), self.to_pay(new)), (2, 1, 500))


class TestTheSwitchAndTheTestArguments(ReminderCase):
	def test_the_daily_run_is_skipped_while_the_switch_is_off_but_a_test_and_a_dry_run_work(self):
		self.server_paid_until("2027-01-30")
		self.configure(payment_reminders_enabled=0)

		self.assertEqual(reminders.run(), {"skipped": "off"})
		self.assertEqual(self.sent, [])
		dry = reminders.run(dry=True)
		self.assertGreaterEqual(dry["visited"], 1)
		self.assertEqual((self.sent, self.open_order()), ([], None))  # a dry run writes and sends nothing
		self.assertEqual(self.go("2027-01-23")["letters"], 1)  # a named test run is not gated

	def test_a_dry_run_of_one_server_needs_no_address_and_writes_nothing(self):
		self.server_paid_until("2027-01-30")

		report = reminders.run(as_of="2027-01-23", only="tsth-acme", dry=True)

		self.assertEqual(report["plan"], [("tsth-acme", "regular", False, 1)])
		self.assertEqual((self.sent, self.open_order(), report["letters"]), ([], None, 0))

	def test_a_server_that_is_busy_is_counted_as_skipped_and_a_failure_is_logged_with_its_traceback(self):
		self.server_paid_until("2027-01-30")
		self.go("2027-01-23")
		with patch.object(payment_state, "document_lock", lambda *a, **kw: nullcontext(False)):
			self.assertEqual(self.go("2027-01-26")["skipped"], 1)  # a press of Pay holds the order
		with patch.object(reminders, "next_letter", side_effect=RuntimeError("boom")):
			report = self.go("2027-01-26")

		self.assertEqual((report["errors"], report["skipped"]), (1, 0))
		log = frappe.get_all("Error Log", filters={"error": ["like", "%tsth-acme%boom%"]}, pluck="name")
		self.assertTrue(log)
		self.assertIn("Traceback", frappe.db.get_value("Error Log", log[0], "error"))

	def test_a_renewal_that_cannot_be_made_still_commits_what_was_written(self):
		self.server_paid_until("2027-01-30")
		self.go("2027-01-23")
		old = self.open_order()
		frappe.db.set_value("Sales Order", old, "creation", state.utcnow() - timedelta(days=3))
		seats = self.topup("tsth-acme", kind="seats", seats=2, **UAH)
		frappe.db.set_value(
			"Sales Order", seats, {"hosting_state": "done", cart.PAID_AT: state.utcnow() - timedelta(days=1)}
		)
		frappe.db.commit()
		frappe.db.delete("Error Log", {"error": ["like", "%does not fit the order%"]})  # of an earlier run
		frappe.db.commit()
		with patch.object(servers, "price", lambda: (None, None)):
			report = self.go("2027-01-26")

		def other_connection():  # what another request sees: only what was committed
			return (
				frappe.db.get_value("Sales Order", old, "status"),
				bool(frappe.db.exists("Error Log", {"error": ["like", "%does not fit the order%"]})),
			)

		results, errors = run_threads(frappe.local.site, [other_connection])

		self.assertEqual((report["orders"], report["letters"], report["errors"]), (0, 0, 0))
		self.assertEqual((errors, results), ([], [("Closed", True)]))

	def test_a_stale_order_is_closed_under_its_own_payment_lock(self):
		self.server_paid_until("2027-01-30")
		self.go("2027-01-23")
		old = self.open_order()
		frappe.db.set_value("Sales Order", old, "creation", state.utcnow() - timedelta(days=3))
		seats = self.topup("tsth-acme", kind="seats", seats=2, **UAH)
		frappe.db.set_value(
			"Sales Order", seats, {"hosting_state": "done", cart.PAID_AT: state.utcnow() - timedelta(days=1)}
		)
		frappe.db.commit()
		asked = []
		real = payment_state.document_lock

		def spy(doctype, name, *a, **kw):
			asked.append(name)
			return real(doctype, name, *a, **kw)

		with patch.object(payment_state, "document_lock", spy):
			self.go("2027-01-26")

		self.assertIn(old, asked)
		self.assertEqual(frappe.db.get_value("Sales Order", old, "status"), "Closed")

	def test_the_order_page_of_a_closed_renewal_says_it_is_no_longer_valid(self):
		from fossdoc_shop.tests.seed import use_language

		self.server_paid_until("2027-01-30")
		self.go("2027-01-23")
		old = self.open_order()
		frappe.db.set_value("Sales Order", old, "status", "Closed")
		html = (Path(frappe.get_app_path("fossdoc_shop")) / "templates" / "pages" / "order.html").read_text(
			encoding="utf-8"
		)
		self.assertIn("{% elif order_closed %}", html)
		doc = frappe.get_doc("Sales Order", old)
		self.assertTrue(is_closed_renewal(doc, False, cart.hosted(doc)))
		doc.advance_paid = 300  # a paid order that was closed afterwards keeps its Paid pill
		self.assertFalse(is_closed_renewal(doc, True, cart.hosted(doc)))
		for lang, text in (("uk", "більше не діє"), ("ru", "больше не действует"), ("en", "no longer valid")):
			use_language(self, lang)
			self.assertIn(text, frappe._("Це замовлення більше не діє. Актуальну оплату дивіться в розділі"))

	def test_a_dry_run_lists_what_would_be_done(self):
		self.server_paid_until("2027-01-30")
		with patch.object(reminders, "clock", lambda as_of=None: datetime(2027, 1, 23, 12)):
			report = reminders.run(dry=True)

		self.assertIn(("tsth-acme", "regular", False, 1), report["plan"])
		self.assertEqual(
			(self.sent, self.open_order(), report["orders"], report["letters"]), ([], None, 0, 0)
		)

	def test_the_hosting_switch_gates_everything(self):
		self.configure(enabled=0)
		self.assertEqual(reminders.run(dry=True), {"skipped": "off"})

	def test_a_test_run_needs_one_server_and_one_address(self):
		for kw in (
			{"only": "tsth-acme"},
			{"mail_to": TO},
			{"as_of": "2027-01-23"},
			{"as_of": "2027-01-23", "only": "tsth-acme"},
		):
			with self.subTest(kw=kw), self.assertRaises(ValueError):
				reminders.run(**kw)

	def test_a_test_run_touches_only_the_named_server_and_mails_only_the_address(self):
		self.server_paid_until("2027-01-30", "tsth-one")
		self.server_paid_until("2027-01-30", "tsth-two")

		self.go("2027-01-23", "tsth-one")

		self.assertEqual((self.open_order("tsth-one") is not None, self.open_order("tsth-two")), (True, None))
		self.assertEqual([m["recipients"] for m in self.sent], [[TO]])

	def test_the_cron_entry_only_queues_the_run_on_the_long_queue(self):
		reminders.enqueue_run()
		(job,) = self.jobs("reminders.run")
		self.assertEqual((job["queue"], job["timeout"], job["deduplicate"]), ("long", 3600, True))
		self.assertEqual(
			frappe.get_hooks("scheduler_events")["cron"]["0 9 * * *"],
			["fossdoc_shop.hosting.reminders.enqueue_run"],
		)

	def test_every_server_is_visited_in_batches_and_a_broken_one_does_not_stop_the_rest(self):
		for name in ("tsth-a1", "tsth-a2", "tsth-a3", "tsth-a4", "tsth-a5"):
			self.server_paid_until("2027-01-30", name)
		real = reminders.step

		def step(server, *args):
			if server.name == "tsth-a2":
				raise RuntimeError("broken")
			return real(server, *args)

		with (
			patch.object(reminders, "BATCH", 2),
			patch.object(reminders, "step", step),
			patch.object(reminders, "clock", lambda as_of=None: datetime(2027, 1, 23, 12)),
		):
			report = reminders.run()

		self.assertEqual((report["errors"], report["orders"]), (1, 4))
		self.assertGreaterEqual(report["visited"], 5)
		self.assertIsNone(self.open_order("tsth-a2"))
		self.assertTrue(all(self.open_order(f"tsth-a{i}") for i in (1, 3, 4, 5)))


class TestTheOpenOrderOfTheCustomer(ReminderCase):
	def test_the_button_of_the_customer_returns_the_open_order_and_puts_nothing_into_the_cart(self):
		self.server_paid_until("2027-01-30")
		self.go("2027-01-23")
		order = self.open_order()
		frappe.set_user(ADMIN)

		answer = api.save_cart_topup("tsth-acme", "renew")

		self.assertEqual((answer["order"], answer["cart"]), (order, False))
		self.assertIsNone(
			api.save_cart_topup("tsth-acme", "seats", 2).get("order")
		)  # added seats are another matter

	def test_without_an_open_order_the_button_works_as_before(self):
		self.server_paid_until("2027-01-30")
		frappe.set_user(ADMIN)

		answer = api.save_cart_topup("tsth-acme", "renew")

		self.assertNotIn("order", answer)
		self.assertEqual(answer["line"], {"item_code": RENTAL, "qty": 3})

	def test_a_cart_that_waited_cannot_make_a_second_open_order_but_added_seats_can_be_ordered(self):
		self.server_paid_until("2027-01-30")
		self.go("2027-01-23")

		with self.assertRaises(frappe.ValidationError):
			self.topup("tsth-acme", kind="renew", **UAH)
		seats = self.topup("tsth-acme", kind="seats", seats=2, **UAH)

		self.assertTrue(frappe.db.exists("Sales Order", seats))

	def test_an_old_renewal_that_a_later_payment_made_stale_is_closed_and_cannot_be_paid(self):
		self.server_paid_until("2027-01-30")
		self.go("2027-01-23")
		old = self.open_order()
		frappe.db.set_value("Sales Order", old, "creation", state.utcnow() - timedelta(days=3))
		# a seats order is paid after it: the old renewal does not fit the seats any more
		seats = self.topup("tsth-acme", kind="seats", seats=2, **UAH)
		frappe.db.set_value(
			"Sales Order",
			seats,
			{"hosting_state": "done", cart.PAID_AT: state.utcnow() - timedelta(days=1)},
		)
		frappe.db.commit()
		self.assertIsNone(self.open_order())

		self.go("2027-01-26")

		self.assertEqual(frappe.db.get_value("Sales Order", old, "status"), "Closed")
		new = self.open_order()
		self.assertNotEqual(new, old)
		closed = frappe.get_doc("Sales Order", old)
		self.assertEqual(unpaid_amount(closed), 0)  # no Pay button on the page
		with (
			patch("erpnext.controllers.website_list_for_contact.has_website_permission", return_value=True),
			self.assertRaises(frappe.ValidationError),
		):
			overrides.make_payment_request(dt="Sales Order", dn=old)  # and the wrapper refuses it


class TestPayAndTheJob(ReminderCase):
	def test_a_press_of_pay_during_the_fee_waits_for_the_commit_and_sees_the_new_sum(self):
		"""The job is held between the fee and its commit; a press of Pay starts then. It must wait for the lock of the order and
		then read the order WITH the fee (never a payment request for the old sum)."""
		self.server_paid_until("2027-01-30")
		self.series("tsth-acme", "", "2027-01-23", "2027-01-30")
		order = self.open_order()
		site = frappe.local.site
		held = {}
		real = reminders.queue_letter

		def slow(*args, **kw):
			held["at"] = time.monotonic()
			time.sleep(1.5)  # the press of Pay comes now and waits for the lock
			return real(*args, **kw)

		def job():
			return reminders.run(as_of="2027-02-02", only="tsth-acme", mail_to=TO)

		def press():
			for _ in range(200):  # the job may fail before it gets there: do not wait for ever
				if "at" in held:
					break
				time.sleep(0.05)
			with payment_state.document_lock("Sales Order", order, 10) as got:
				waited = time.monotonic() - held["at"]
				frappe.db.commit()  # as the wrapper does: a fresh snapshot after the lock
				return got, waited, unpaid_amount(frappe.get_doc("Sales Order", order))

		real_lock = payment_state.document_lock

		@contextmanager
		def lingering(*args, **kw):
			with real_lock(*args, **kw) as got:
				yield got
			time.sleep(
				1
			)  # the gap after the release: a job that commits only now has not committed in the lock

		with (
			patch.object(reminders, "queue_letter", slow),
			patch.object(payment_state, "document_lock", lingering),
		):
			results, errors = run_threads(site, [job, press])

		self.assertEqual(errors, [])
		got, waited, amount = results[1]
		self.assertTrue(got)
		self.assertGreater(waited, 1.0)  # it waited for the job
		self.assertEqual(amount, 500)  # and saw the fee
		self.assertEqual(results[0]["fees"], 1)

	def test_a_payment_that_came_first_leaves_no_second_order(self):
		self.server_paid_until("2027-01-30")
		self.go("2027-01-23")
		order = self.open_order()
		self.pay(order)  # the customer paid it: it is a paid order on its way, `topup_order` marks it

		report = self.go("2027-01-26")

		self.assertEqual((report["orders"], report["letters"]), (0, 0))
		self.assertEqual(
			frappe.db.count("Sales Order", {"hosting_subdomain": "tsth-acme", "docstatus": 1}), 1
		)

	def test_two_jobs_at_once_make_one_order_and_one_letter(self):
		self.server_paid_until("2027-01-30")
		site = frappe.local.site

		def job():
			return reminders.run(as_of="2027-01-23", only="tsth-acme", mail_to=TO)

		results, errors = run_threads(site, [job, job, job])

		self.assertEqual(errors, [])
		self.assertEqual(sum(r["letters"] for r in results), 1)
		self.assertEqual(
			frappe.db.count("Sales Order", {"hosting_subdomain": "tsth-acme", "docstatus": 1}), 1
		)
		self.assertEqual(len(self.sent), 1)


class TestOldCodeBeforeTheMigration(ReminderCase):
	def test_a_save_of_an_order_works_while_a_control_field_has_no_column_yet(self):
		order = self.make_order("tsth-new")
		with patch.object(cart, "CONTROL_FIELDS", (*cart.CONTROL_FIELDS, "hosting_not_yet_made")):
			doc = frappe.get_doc("Sales Order", order)
			doc.save()  # keep_control_fields reads only the fields that the DocType knows

		self.assertTrue(frappe.db.exists("Sales Order", order))
