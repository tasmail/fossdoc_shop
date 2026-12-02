"""The base of the tests of the hand-over: committed orders of a rented server and the clean-up of everything they leave.

These tests commit (the hand-over claims an order from another connection and a lease is read by another request), so the
base removes what it made. They need the dev bench (`dev-bench/run.sh test fossdoc_shop`).
"""

import threading
from datetime import timedelta
from unittest.mock import patch

import frappe
from cryptography.hazmat.primitives.asymmetric import rsa
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, now_datetime, nowdate

from fossdoc_shop import licensing
from fossdoc_shop.hosting import cart, namecheck, plan, store
from fossdoc_shop.tests.test_licensing import key_xml

PREFIX = "tsth"
ADMIN = "hosthand-admin@example.org"
PAYER = "hosthand-payer@example.org"
OTHER = "hosthand-other@example.org"
RENTAL = cart.RENTAL_ITEM
SETTINGS = "Hosting Settings"
SETTING_FIELDS = (
	"enabled",
	"automatic_transport",
	"host",
	"reserved_names",
	"handover_attempts",
	"attention_hours",
	"rental_months",
	"payment_reminders_enabled",
)


DEFAULTED = ("order_public_key", "host_repository", "host_workflow", "failure_mail", "reserved_names")


def forget_defaulted_settings():
	"""A save of the settings writes every field; the fields that have a default of the DocType go back to "never saved",
	so that the next test sees the default and not a leftover."""
	frappe.db.sql("DELETE FROM tabSingles WHERE doctype = %s AND field IN %s", (SETTINGS, DEFAULTED))
	frappe.db.commit()
	frappe.clear_cache(doctype=SETTINGS)


def make_user(email):
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": "Hand", "send_welcome_email": 0}
		).insert(ignore_permissions=True)


def make_item(code):
	if not frappe.db.exists("Item", code):
		frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": code,
				"item_name": code,
				"item_group": frappe.db.get_value("Item Group", {"is_group": 0}, "name"),
				"stock_uom": "Nos",
				"is_stock_item": 0,
			}
		).insert(ignore_permissions=True)


class HostedCase(FrappeTestCase):
	"""Orders of a rented server, paid by calling the hook (the payment itself is not the subject)."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.a_row_exists("Company"):
			from erpnext.setup.utils import before_tests

			before_tests()

	def setUp(self):
		frappe.set_user("Administrator")
		for email in (ADMIN, PAYER, OTHER):
			make_user(email)
		for code in (RENTAL, "FD-SEAT", "FD-DB-mysql"):
			make_item(code)
		self.settings_before = {f: frappe.db.get_single_value(SETTINGS, f) for f in SETTING_FIELDS}
		self.key = key_xml(rsa.generate_private_key(public_exponent=65537, key_size=2048))
		self.originals = (licensing.license_version, licensing.license_key)
		licensing.license_version, licensing.license_key = (lambda: "7.4"), (lambda: self.key)
		self.customer = self.make_customer()
		self.clean()
		self.configure(
			enabled=1,
			transport="manual",
			host="node1",
			handover_attempts=3,
			attention_hours=24,
		)
		# no real network: every name is free in the DNS of the tests unless a test says `self.dns[name] = ...`
		self.dns = {}
		self.dns_calls = []

		def resolve(domain):
			self.dns_calls.append(domain)
			return self.dns.get(domain.split(".")[0], namecheck.FREE)

		self.resolver = patch.object(namecheck, "lookup", resolve)
		self.resolver.start()
		# the days of the tests are UTC days unless a test says another zone of the site
		self.zone = patch.object(plan, "site_zone", lambda: getattr(self, "site_zone", "UTC"))
		self.zone.start()
		# a fake transport is named by the word of `configure(transport=...)`
		real_settings = store.settings

		def settings():
			config = real_settings()
			if config["transport"] == "automatic" and getattr(self, "transport_word", "manual") not in (
				"manual",
				"automatic",
			):
				config["transport"] = self.transport_word
			return config

		self.settings_patch = patch.object(store, "settings", settings)
		self.settings_patch.start()
		self.enqueued = []
		self.enqueue = patch.object(
			frappe, "enqueue", lambda method, **kw: self.enqueued.append((method, kw))
		)
		self.enqueue.start()

	def tearDown(self):
		self.zone.stop()
		self.settings_patch.stop()
		self.resolver.stop()
		self.enqueue.stop()
		licensing.license_version, licensing.license_key = self.originals
		frappe.set_user("Administrator")
		frappe.db.rollback()
		self.clean()
		for field, value in self.settings_before.items():
			frappe.db.set_single_value(SETTINGS, field, value)
		forget_defaulted_settings()
		frappe.clear_cache(doctype=SETTINGS)
		frappe.db.commit()

	def configure(self, **values):
		"""Set fields of Hosting Settings. `transport` is a test's word for the choice: `manual`, `automatic` or the name
		of a fake transport (any other word is the automatic way with that name registered by the test)."""
		if "transport" in values:
			self.transport_word = values.pop("transport")
			values["automatic_transport"] = 0 if self.transport_word == "manual" else 1
		for field, value in values.items():
			frappe.db.set_single_value(SETTINGS, field, value)
		frappe.db.commit()
		frappe.clear_cache(doctype=SETTINGS)

	def make_customer(self):
		name = "Hosting Hand-over Customer"
		if not frappe.db.exists("Customer", name):
			frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": name,
					"customer_type": "Company",
					"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}, "name"),
					"territory": frappe.db.get_value("Territory", {"is_group": 0}, "name"),
				}
			).insert(ignore_permissions=True)
		return name

	def clean(self):
		orders = frappe.get_all("Sales Order", filters={"customer": self.customer}, pluck="name")
		for order in orders:
			for file in frappe.get_all(
				"File",
				filters={"attached_to_doctype": "Sales Order", "attached_to_name": order},
				pluck="name",
			):
				frappe.delete_doc(
					"File", file, force=True, ignore_permissions=True
				)  # the file of the disk goes too
			frappe.db.delete("Comment", {"reference_doctype": "Sales Order", "reference_name": order})
			frappe.db.delete("Payment Request", {"reference_name": order})
			frappe.db.set_value(
				"Sales Order", order, "docstatus", 0
			)  # an order that the job submitted is deleted too
			frappe.delete_doc("Sales Order", order, force=True, ignore_permissions=True)
		frappe.db.delete("Hosted Domain", {"name": ["like", f"{PREFIX}%"]})
		frappe.db.delete("Email Queue", {"reference_doctype": "Sales Order"})
		frappe.db.delete("Error Log", {"method": ["like", "%hand-over%"]})
		frappe.db.commit()

	def reserve(self, name, account=ADMIN, status="reserved", minutes=30, **fields):
		frappe.get_doc(
			{
				"doctype": "Hosted Domain",
				"subdomain": name,
				"status": status,
				"account": account,
				"org_name": "Acme",
				"admin_email": account,
				"expires_at": now_datetime() + timedelta(minutes=minutes),
				**fields,
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()

	def make_order(self, name="tsth-acme", items=((RENTAL, 3),), account=ADMIN, reserve=True, **fields):
		"""A saved Sales Order of the cart as the checkout leaves it: the name, the organisation and the frozen e-mail."""
		if reserve and not frappe.db.exists("Hosted Domain", name):
			self.reserve(name, account, admin_email=fields.get("admin_email") or account)
		delivery = add_days(nowdate(), 7)
		order = frappe.get_doc(
			{
				"doctype": "Sales Order",
				"customer": self.customer,
				"order_type": cart.CART_ORDER_TYPE,
				"contact_email": account,
				"delivery_date": delivery,
				"language": fields.pop("language", "uk"),
				cart.SUBDOMAIN: name,
				cart.ORG_NAME: fields.pop("org_name", "Acme"),
				cart.ADMIN_EMAIL: fields.pop("admin_email", account),
				"items": [{"item_code": c, "qty": q, "rate": 1, "delivery_date": delivery} for c, q in items],
				**fields,
			}
		)
		order.flags.ignore_mandatory = True
		order.insert(ignore_permissions=True)
		frappe.db.commit()
		return order.name

	def pay(self, order, name="PAY-1", paid_at=None):
		"""What `PaymentRequest.set_as_paid` calls after the licence and the letter."""
		from fossdoc_shop.hosting import handover

		request = frappe._dict(reference_doctype="Sales Order", reference_name=order, name=name)
		handover.on_paid(request, paid_at)
		frappe.db.commit()

	def row(self, order, *fields):
		return frappe.db.get_value("Sales Order", order, list(fields), as_dict=True)

	def hosting_state(self, order):
		return frappe.db.get_value("Sales Order", order, cart.STATE)

	def domain(self, name):
		return frappe.db.get_value("Hosted Domain", name, ["status", "first_order"], as_dict=True)

	def jobs(self, method_end):
		return [kw for method, kw in self.enqueued if method.endswith(method_end)]


def in_connection(site, work):
	"""Run `work` on a connection of its own (a thread of the request is one): the race tests start these."""
	frappe.init(site=site)
	frappe.connect()
	try:
		frappe.set_user("Administrator")
		return work()
	finally:
		try:
			frappe.db.commit()
		finally:
			frappe.destroy()


def run_threads(site, targets):
	results, errors = [None] * len(targets), []
	start = threading.Barrier(len(targets))

	def runner(i, target):
		try:
			start.wait()
			results[i] = in_connection(site, target)
		except Exception as error:  # noqa: BLE001 - a worker that fails must fail the test
			errors.append(error)

	threads = [threading.Thread(target=runner, args=(i, t)) for i, t in enumerate(targets)]
	for t in threads:
		t.start()
	for t in threads:
		t.join(timeout=60)
	return results, errors
