"""The carried-over points of the review of the rental licence (M3), tested with the hand-over's orders: the moment of
the payment, one file per order when two calls come at once, the files of several orders, the term setting, the purchase
that must not take an end date, and the order that mixes the rental with the digital signature."""

import time
from datetime import datetime, timedelta

import frappe

from fossdoc_shop import licensing
from fossdoc_shop.hosting import cart, state, store
from fossdoc_shop.tests.hosting_case import RENTAL, HostedCase, run_threads


class TestPaymentMoment(HostedCase):
	def test_the_end_counts_from_the_payment_moment_that_the_hook_passes_not_from_the_call(self):
		order = self.make_order()
		paid_at = datetime(2026, 1, 31, 10, 30, 15)

		file = licensing.issue_for_order(order, paid_at=paid_at)

		content = frappe.get_doc("File", file).get_content()
		end = licensing.expiry_of(content.encode("utf-8") if isinstance(content, str) else content)
		# one month paid (31 Jan -> 28 Feb, the last day of the shorter month), then the buffer of one month from the
		# anchor day (the 31st): 31 March, the day does not drift
		self.assertEqual(end, datetime(2026, 3, 31, 10, 30, 15))

	def test_a_later_call_uses_the_payment_time_that_the_order_kept(self):
		order = self.make_order()
		paid_at = state.utcnow() - timedelta(days=20)
		frappe.db.set_value("Sales Order", order, cart.PAID_AT, paid_at)

		file = licensing.issue_for_order(order)

		content = frappe.get_doc("File", file).get_content()
		end = licensing.expiry_of(content.encode("utf-8") if isinstance(content, str) else content)
		self.assertEqual(
			end,
			paid_at.replace(microsecond=0)
			+ licensing.relativedelta(months=1)
			+ licensing.relativedelta(months=1),
		)

	def test_the_term_setting_is_used_with_the_payment_moment(self):
		self.configure(rental_months=5)
		order = self.make_order()
		file = licensing.issue_for_order(order, paid_at=datetime(2026, 1, 15, 8, 0, 0))

		content = frappe.get_doc("File", file).get_content()
		self.assertEqual(
			licensing.expiry_of(content.encode("utf-8") if isinstance(content, str) else content),
			datetime(2026, 7, 15, 8, 0, 0),  # five months paid, plus the buffer
		)


class TestOneFilePerOrder(HostedCase):
	def files(self, order):
		return frappe.get_all(
			"File", filters={"attached_to_doctype": "Sales Order", "attached_to_name": order}, pluck="name"
		)

	def test_two_first_calls_at_once_attach_one_licence_and_both_return_it(self):
		order = self.make_order()
		site = frappe.local.site
		real = licensing.generate

		def slow(*args, **kwargs):
			time.sleep(1.0)  # the first caller holds the claim while the others arrive
			return real(*args, **kwargs)

		licensing.generate = slow
		self.addCleanup(setattr, licensing, "generate", real)

		results, errors = run_threads(site, [lambda: licensing.issue_for_order(order) for _ in range(4)])

		self.assertEqual(errors, [])
		self.assertEqual(len(set(results)), 1)
		self.assertEqual(self.files(order), [results[0]])

	def test_the_licences_of_several_orders_are_each_found_though_frappe_renames_the_later_files(self):
		first = self.make_order("tsth-one")
		second = self.make_order("tsth-two")
		third = self.make_order("tsth-three")

		files = [licensing.issue_for_order(o) for o in (first, second, third)]

		names = [frappe.db.get_value("File", f, "file_name") for f in files]
		self.assertEqual(len(set(files)), 3)
		self.assertTrue(
			all(licensing.issued_file(o) == f for o, f in zip((first, second, third), files, strict=True))
		)
		self.assertTrue(
			all(licensing.issue_for_order(o) == f for o, f in zip((first, second, third), files, strict=True))
		)
		self.assertTrue(any(name != "License.xml" for name in names), names)  # the collision does happen
		for o in (first, second, third):
			self.assertEqual(len(self.files(o)), 1)

	def test_a_file_of_the_order_with_another_name_is_not_taken_for_the_licence(self):
		order = self.make_order()
		frappe.get_doc(
			{
				"doctype": "File",
				"file_name": "License-notes.xml",
				"attached_to_doctype": "Sales Order",
				"attached_to_name": order,
				"is_private": 1,
				"content": b"<x/>",
			}
		).insert(ignore_permissions=True)

		self.assertIsNone(licensing.issued_file(order))


class TestPurchaseAndMix(HostedCase):
	def test_a_purchase_spec_with_an_end_is_refused_not_silently_changed(self):
		with self.assertRaises(ValueError):
			licensing.Spec(
				owner="x", users=1, version="7.4", profile="purchase", expires=datetime(2027, 1, 1)
			)
		self.assertEqual(
			licensing.Spec(owner="x", users=1, version="7.4", profile="purchase").profile, "purchase"
		)

	def test_the_rental_with_the_digital_signature_goes_to_the_manager_and_the_hand_over_flags_it(self):
		rental = licensing.Rental(months=2, paid_at=datetime(2026, 1, 1))
		lines = [{"item_code": RENTAL, "qty": 3}, {"item_code": "FD-ECP-SEAT", "qty": 1}]
		self.assertIsNone(licensing.spec_from_lines(lines, "x", "7.4", rental))
		self.assertIsNone(
			licensing.spec_from_lines([lines[0], {"item_code": "FD-ECP-Bitis", "qty": 1}], "x", "7.4", rental)
		)
		self.assertIsNotNone(
			licensing.spec_from_lines([lines[0], {"item_code": "FD-DB-mysql", "qty": 1}], "x", "7.4", rental)
		)


class TestTermSetting(HostedCase):
	def save(self, value):
		doc = frappe.get_doc("Hosting Settings")
		doc.rental_months = value
		doc.save(ignore_permissions=True)
		frappe.clear_cache(doctype="Hosting Settings")
		return doc

	def test_an_empty_value_is_the_default_and_the_bounds_are_one_and_thirty_six(self):
		self.assertEqual(self.save(0).rental_months, 1)  # one payment pays for one month
		self.assertEqual(store.settings()["rental_months"], 1)
		self.assertEqual(self.save(1).rental_months, 1)
		self.assertEqual(self.save(36).rental_months, 36)
		for bad in (-1, 37):
			with self.assertRaises(frappe.ValidationError):
				self.save(bad)

	def test_the_buffer_has_a_default_of_one_month_and_bounds_of_zero_and_twelve(self):
		def save(value):
			doc = frappe.get_doc("Hosting Settings")
			doc.licence_buffer_months = value
			doc.save(ignore_permissions=True)
			frappe.clear_cache(doctype="Hosting Settings")
			return doc

		self.assertEqual(save(0).licence_buffer_months, 0)  # no buffer is a value
		self.assertEqual(store.settings()["licence_buffer_months"], 0)
		self.assertEqual(save(12).licence_buffer_months, 12)
		for bad in (-1, 13):
			with self.assertRaises(frappe.ValidationError):
				save(bad)
		frappe.db.sql(
			"DELETE FROM tabSingles WHERE doctype = 'Hosting Settings' AND field = 'licence_buffer_months'"
		)
		frappe.clear_cache(doctype="Hosting Settings")
		self.assertEqual(store.settings()["licence_buffer_months"], 1)  # never set: the default
		frappe.db.set_single_value("Hosting Settings", "licence_buffer_months", 99)
		self.assertEqual(store.settings()["licence_buffer_months"], 12)

	def test_a_value_that_bypassed_the_form_is_clamped_where_it_is_read(self):
		frappe.db.set_single_value("Hosting Settings", "rental_months", 500)
		frappe.clear_cache(doctype="Hosting Settings")
		self.assertEqual(store.settings()["rental_months"], 36)
		frappe.db.set_single_value("Hosting Settings", "rental_months", -4)
		self.assertEqual(store.settings()["rental_months"], 1)

	def test_the_other_settings_have_defaults_and_a_floor(self):
		for field in ("handover_attempts", "attention_hours"):
			doc = frappe.get_doc("Hosting Settings")
			doc.set(field, 0)
			doc.save(ignore_permissions=True)
			self.assertGreaterEqual(doc.get(field), 1)
			doc.set(field, -1)
			with self.assertRaises(frappe.ValidationError):
				doc.save(ignore_permissions=True)
		frappe.clear_cache(doctype="Hosting Settings")
		config = store.settings()
		self.assertEqual(
			(config["max_attempts"], config["attention_hours"], config["transport"]), (5, 24, "manual")
		)
