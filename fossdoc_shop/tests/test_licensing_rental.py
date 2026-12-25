"""The `rental` profile of the licence: the licence of a hosted server that the shop makes at payment.

The golden files of the purchase and the demo licence are tested in test_licensing_golden.py; this module tests the
new profile, its module set against the old calculator and the generator of the product, and the way an order gets it.
"""

import base64
import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import frappe
from frappe.tests.utils import FrappeTestCase
from lxml import etree

from fossdoc_shop import licensing
from fossdoc_shop.tests.seed import use_language
from fossdoc_shop.tests.test_licensing import key_xml, lines

FIXTURES = Path(__file__).parent / "fixtures"
NS = {"l": licensing.LICENSE_NS, "d": licensing.DSIG_NS}


def fixture_lines(name: str) -> list[str]:
	return [
		line.strip()
		for line in (FIXTURES / name).read_text(encoding="utf-8").splitlines()
		if line.strip() and not line.startswith("#")
	]


def parse(data: bytes):
	return etree.fromstring(data[3:], etree.XMLParser(remove_blank_text=True))  # as .NET loads a file


def info_names(root) -> list[str]:
	return [etree.QName(child).localname for child in root.find("l:Info", NS)]


class TestRentalSpec(FrappeTestCase):
	def test_a_spec_knows_its_profile_and_an_old_call_keeps_the_old_meaning(self):
		self.assertEqual(licensing.Spec(owner="x", users=1, version="7.4").profile, "purchase")
		self.assertEqual(
			licensing.Spec(owner="x", users=1, version="7.4", expires=datetime(2027, 1, 1)).profile, "demo"
		)
		with self.assertRaises(ValueError):
			licensing.Spec(owner="x", users=1, version="7.4", profile="trial")
		with self.assertRaises(ValueError):  # a rental without an end would never lapse
			licensing.Spec(owner="x", users=1, version="7.4", profile="rental")

	def test_the_users_are_the_users_of_the_line_and_no_administrator_is_added(self):
		rental = licensing.Rental(months=2, paid_at=datetime(2026, 11, 28, 10, 0, 0))

		spec = licensing.spec_from_lines(
			lines(("FD-RENT-SEAT", 7), ("FD-DB-mysql", 1), ("FD-SRV-INSTALL", 1)), "ТОВ Тест", "7.4", rental
		)

		self.assertEqual((spec.profile, spec.users, spec.ecp_users, spec.version), ("rental", 7, 0, "7.4"))
		self.assertEqual(spec.tags, licensing.RENTAL_TAGS)

	def test_without_the_rental_terms_a_rental_line_is_left_to_a_manager_as_before(self):
		self.assertIsNone(licensing.spec_from_lines(lines(("FD-RENT-SEAT", 3)), "x", "7.4"))
		self.assertIsNone(licensing.spec_from_lines(lines(("FD-RENT-SEAT", 3)), "x", "7.4", None))

	def test_an_order_that_mixes_the_rental_with_licensed_lines_gets_no_licence(self):
		rental = licensing.Rental(months=2, paid_at=datetime(2026, 11, 28))
		for other in ("FD-SEAT", "FD-MOD-history", "FD-MOD-sev", "FD-ECP-Bitis", "FD-ECP-SEAT", "OTHER-ITEM"):
			with self.subTest(other):
				self.assertIsNone(
					licensing.spec_from_lines(lines(("FD-RENT-SEAT", 3), (other, 1)), "x", "7.4", rental)
				)

	def test_a_rental_of_no_users_gets_no_licence_and_several_lines_add_up(self):
		rental = licensing.Rental(months=2, paid_at=datetime(2026, 11, 28))
		self.assertIsNone(licensing.spec_from_lines(lines(("FD-RENT-SEAT", 0)), "x", "7.4", rental))
		self.assertEqual(
			licensing.spec_from_lines(
				lines(("FD-RENT-SEAT", 2), ("FD-RENT-SEAT", 3)), "x", "7.4", rental
			).users,
			5,
		)

	def test_the_terms_do_not_change_an_order_without_the_rental_item(self):
		rental = licensing.Rental(months=2, paid_at=datetime(2026, 11, 28))
		spec = licensing.spec_from_lines(lines(("FD-SEAT", 4), ("FD-MOD-history", 1)), "x", "7.4", rental)
		self.assertEqual((spec.profile, spec.expires, spec.tags), ("purchase", None, ["History"]))


class TestRentalExpiry(FrappeTestCase):
	"""ExpireDate = the moment of the payment + the months, in UTC, the way the server parses it."""

	def end(self, paid_at, months=2):
		return licensing.rental_spec("x", 1, "7.4", licensing.Rental(months, paid_at)).expires

	def test_the_end_is_the_payment_plus_the_term_with_the_time_kept(self):
		self.assertEqual(self.end(datetime(2026, 11, 28, 10, 15, 30)), datetime(2027, 1, 28, 10, 15, 30))
		self.assertEqual(self.end(datetime(2026, 11, 28, 10, 15, 30), 1), datetime(2026, 12, 28, 10, 15, 30))
		self.assertEqual(self.end(datetime(2026, 11, 28, 10, 15, 30), 12), datetime(2027, 11, 28, 10, 15, 30))

	def test_a_month_end_is_clamped_to_the_last_day_of_the_shorter_month(self):
		self.assertEqual(self.end(datetime(2026, 12, 31, 23, 59, 59)), datetime(2027, 2, 28, 23, 59, 59))
		self.assertEqual(
			self.end(datetime(2027, 12, 31, 8, 0, 0)), datetime(2028, 2, 29, 8, 0, 0)
		)  # leap year
		self.assertEqual(self.end(datetime(2026, 1, 31, 0, 0, 0), 1), datetime(2026, 2, 28, 0, 0, 0))
		self.assertEqual(self.end(datetime(2026, 8, 31, 12, 0, 0), 1), datetime(2026, 9, 30, 12, 0, 0))
		self.assertEqual(self.end(datetime(2026, 3, 30, 12, 0, 0), 2), datetime(2026, 5, 30, 12, 0, 0))

	def test_the_microseconds_are_dropped(self):
		self.assertEqual(self.end(datetime(2026, 11, 28, 10, 0, 0, 999999)), datetime(2027, 1, 28, 10, 0, 0))

	def test_the_moment_of_the_payment_is_read_in_utc_and_not_in_the_time_of_the_site(self):
		asked = []

		class FakeDatetime(datetime):
			@classmethod
			def now(cls, tz=None):
				asked.append(tz)
				return datetime(2026, 11, 28, 22, 30, 0, tzinfo=tz)

		original = licensing.datetime
		licensing.datetime = FakeDatetime
		try:
			spec = licensing.rental_spec("x", 1, "7.4", licensing.Rental(months=2))
		finally:
			licensing.datetime = original

		self.assertEqual(asked, [timezone.utc])
		self.assertEqual(spec.expires, datetime(2027, 1, 28, 22, 30, 0))
		self.assertIsNone(spec.expires.tzinfo)

	def test_the_date_is_written_in_the_format_of_the_server(self):
		spec = licensing.rental_spec("x", 1, "7.4", licensing.Rental(2, datetime(2026, 12, 31, 23, 59, 59)))
		root = licensing.build_document(spec, "id-1")
		self.assertEqual(root.findtext("l:Info/l:ExpireDate", namespaces=NS), "02/28/2027 23:59:59")


class TestRentalDocument(FrappeTestCase):
	def setUp(self):
		from cryptography.hazmat.primitives.asymmetric import rsa

		self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
		self.key = key_xml(self.private_key)
		self.spec = licensing.rental_spec(
			"ТОВ Тест", 12, "7.4", licensing.Rental(2, datetime(2026, 11, 28, 10, 0, 0))
		)
		self.data = licensing.generate(self.spec, self.key, "6f6a1c2e-3b4d-4e5f-8a9b-0c1d2e3f4a5b")
		self.root = parse(self.data)

	def test_the_document_is_a_commercial_licence_of_the_type_of_a_purchase_with_an_end(self):
		root = self.root
		self.assertEqual(root.findtext("l:Type", namespaces=NS), "FossDoc")
		self.assertEqual(root.findtext("l:MaxUserAccounts", namespaces=NS), "12")
		self.assertEqual(root.findtext("l:SchemaExtendingAllowed", namespaces=NS), "true")
		self.assertEqual(root.findtext("l:Info/l:Commercial", namespaces=NS), "true")
		self.assertEqual(root.findtext("l:Info/l:LicenseOwner", namespaces=NS), "ТОВ Тест")
		self.assertEqual(root.findtext("l:Info/l:Localization", namespaces=NS), "uk-UA")
		self.assertEqual(root.findtext("l:Info/l:Version", namespaces=NS), "7.4")
		self.assertEqual(root.findtext("l:Info/l:ExpireDate", namespaces=NS), "01/28/2027 10:00:00")

	def test_the_end_can_be_prolonged_and_there_are_no_other_limits(self):
		names = info_names(self.root)
		self.assertNotIn("ExpireDateNotProlongable", names)
		self.assertNotIn("DigitalSignatureUsersCount", names)
		self.assertIsNone(self.root.find("l:MaxConcurrentUsers", NS))
		self.assertIsNone(self.root.find("l:Info/l:MaxConcurrentUsers", NS))

	def test_the_elements_are_in_the_order_of_the_generator_with_every_module_after_the_version(self):
		names = info_names(self.root)
		self.assertEqual(names[:5], ["Commercial", "LicenseOwner", "ExpireDate", "Localization", "Version"])
		self.assertEqual(names[5:], licensing.RENTAL_TAGS)
		for tag in licensing.RENTAL_TAGS:
			self.assertEqual(self.root.findtext(f"l:Info/l:{tag}", namespaces=NS), "true")

	def test_it_is_signed_the_way_the_server_checks_it(self):
		from cryptography.hazmat.primitives import hashes
		from cryptography.hazmat.primitives.asymmetric import padding

		signature = self.root.find("d:Signature", NS)
		value = base64.b64decode(signature.findtext("d:SignatureValue", namespaces=NS))
		canonical = etree.tostring(signature.find("d:SignedInfo", NS), method="c14n", exclusive=True)
		self.private_key.public_key().verify(value, canonical, padding.PKCS1v15(), hashes.SHA1())
		digest = signature.findtext("d:SignedInfo/d:Reference/d:DigestValue", namespaces=NS)
		self.root.remove(signature)
		self.assertEqual(
			digest, base64.b64encode(hashlib.sha1(etree.tostring(self.root, method="c14n")).digest()).decode()
		)

	def test_the_licence_that_is_signed_says_uk_ua_in_info_and_the_signature_covers_it(self):
		# the hosting reads the language once, when the database of a tenant is made: it cannot be fixed afterwards
		self.assertEqual(
			[e.text for e in self.root.iter("{*}Localization")], ["uk-UA"]
		)  # exactly one, with this text
		self.assertEqual(self.root.find("l:Info/l:Localization", NS).text, licensing.LOCALIZATION)
		self.assertIn(b"<Localization>uk-UA</Localization>", self.data.replace(b"\r", b""))

	def test_a_document_without_the_language_gets_it_before_it_is_signed_and_the_signature_still_holds(self):
		from unittest.mock import patch

		original = licensing.build_document

		def without_language(spec, license_id):
			root = original(spec, license_id)
			info = root.find(f"{{{licensing.LICENSE_NS}}}Info")
			info.remove(info.find(f"{{{licensing.LICENSE_NS}}}Localization"))
			return root

		with patch.object(licensing, "build_document", without_language):
			data = licensing.generate(self.spec, self.key, "6f6a1c2e-3b4d-4e5f-8a9b-0c1d2e3f4a5b")
		root = parse(data)

		self.assertEqual(root.findtext("l:Info/l:Localization", namespaces=NS), "uk-UA")
		self.assertEqual(
			info_names(root)[:5], ["Commercial", "LicenseOwner", "ExpireDate", "Localization", "Version"]
		)
		self.assertEqual(data, self.data)  # the same bytes as a document that had it from the start
		# an empty element is filled in, a language that is set is not changed
		empty = licensing.build_document(self.spec, "id-1")
		empty.find("l:Info/l:Localization", NS).text = ""
		self.assertTrue(licensing.ensure_localization(empty, self.spec))
		self.assertEqual(empty.findtext("l:Info/l:Localization", namespaces=NS), "uk-UA")
		kept = licensing.build_document(self.spec, "id-1")
		kept.find("l:Info/l:Localization", NS).text = "en-US"
		self.assertFalse(licensing.ensure_localization(kept, self.spec))
		self.assertEqual(kept.findtext("l:Info/l:Localization", namespaces=NS), "en-US")

	def test_the_demo_and_the_purchase_are_not_affected_by_the_profile(self):
		demo = licensing.Spec(
			owner="x", users=1, version="7.4", tags=["History"], expires=datetime(2027, 1, 1, 0, 0, 0)
		)
		root = licensing.build_document(demo, "id-1")
		self.assertEqual(root.findtext("l:Type", namespaces=NS), "Generic")
		self.assertEqual(root.findtext("l:Info/l:ExpireDateNotProlongable", namespaces=NS), "true")
		self.assertIsNone(root.find("l:Info/l:Commercial", NS))
		purchase = licensing.build_document(licensing.Spec(owner="x", users=1, version="7.4"), "id-1")
		self.assertEqual(purchase.findtext("l:Type", namespaces=NS), "FossDoc")
		self.assertIsNone(purchase.find("l:Info/l:ExpireDate", NS))


class TestRentalModuleSet(FrappeTestCase):
	"""What a rental gets, against the old calculator and against the keys of the generator of the product."""

	def test_the_set_has_the_demo_the_shop_modules_and_the_five_sold_keys_without_repeats(self):
		tags = licensing.RENTAL_TAGS
		self.assertEqual(len(tags), len(set(tags)))
		self.assertTrue(set(licensing.DEMO_TAGS) <= set(tags))
		self.assertEqual(tags[: len(licensing.DEMO_TAGS)], licensing.DEMO_TAGS)
		for known in licensing.MODULE_TAGS.values():
			self.assertTrue(set(known or []) <= set(tags))
		for extra in (
			"MobileID",
			"DocumentArchive",
			"WebPortalIntegration",
			"WebPortalApproval",
			"OnlineEditor",
		):
			self.assertIn(extra, tags)
		self.assertEqual(len(tags), 35)

	def test_every_module_id_of_the_old_calculator_is_in_the_catalogue_of_the_shop_and_has_a_tag(self):
		catalogue = fixture_lines("modules_informer_ids.txt")
		self.assertEqual(len(catalogue), 28)
		self.assertEqual(set(catalogue), set(licensing.MODULE_TAGS))
		self.assertEqual(set(catalogue), set(licensing.RENTAL_MODULE_TAGS))
		always_on = {"fosslook-platform", "storage"}  # the platform has them without an element
		for module in catalogue:
			with self.subTest(module):
				tags = licensing.RENTAL_MODULE_TAGS[module]
				if module in always_on:
					self.assertEqual(tags, [])
				else:
					self.assertTrue(tags)
					self.assertTrue(set(tags) <= set(licensing.RENTAL_TAGS))

	def test_the_modules_that_the_shop_had_no_element_for_are_matched_to_the_keys_of_the_generator(self):
		self.assertEqual(
			{module: licensing.RENTAL_MODULE_TAGS[module] for module in licensing.RENTAL_ONLY_TAGS},
			{
				"assistant": ["EDMS_Assistants"],
				"web_portal": ["WebPortalIntegration", "WebPortalApproval"],
				"sev": ["SEV", "SEV_NPA"],
				"scanning": ["OCRTesseract"],
				"archive": ["DocumentArchive"],
				"qrcode": ["EDMS_BarcodingDocuments"],
				"execution_status": ["EDMS_Workflows_ExecutionStatus"],
			},
		)
		# a purchase of them is still left to a manager: the purchase table is not touched
		for module in licensing.RENTAL_ONLY_TAGS:
			self.assertIsNone(licensing.MODULE_TAGS[module])

	def test_every_tag_of_the_set_is_a_key_that_the_generator_of_the_product_writes(self):
		keys = fixture_lines("generator_info_keys.txt")
		self.assertEqual(len(keys), len(set(keys)))
		# the two keys that the sample License.xml of the server lacks and the generator has
		self.assertIn("SEV_NPA", keys)
		self.assertIn("EDMS_DigitalSignature_DocumentStatus", keys)
		self.assertEqual([tag for tag in licensing.RENTAL_TAGS if tag not in keys], [])

	def test_the_keys_of_the_generator_that_a_rental_does_not_get_are_these(self):
		keys = fixture_lines("generator_info_keys.txt")
		missing = [key for key in keys if key not in licensing.RENTAL_TAGS]
		print("\nGenerator keys that a rental does not get:", ", ".join(missing))
		self.assertEqual(
			missing,
			[
				"FossMailTransport",
				"FossMailTransportLite",
				"Requests",
				"RequestsNBU",
				"WCO",
				"TicketAuthentication",
				"FossLook",
				"Cleaning",
				"NBUGate",
				"ProductDemo",
				"CryptoCertificatesCenter",
				"OCR",
				"EDMS.ECity",
				"NBUPortal",
				"MiddleEast",
				"MiddleEastExtendedDocuments",
				"FossDocMail.Express",
				"UserLicensingBySerialNumber",
			],
		)


class FakeSettingsMixin:
	"""The settings of the hosting and of the licence for the length of a test."""

	def use_hosting(self, enabled=1, months=None):
		frappe.db.set_single_value("Hosting Settings", "enabled", enabled)
		if months is not None:
			frappe.db.set_single_value("Hosting Settings", "rental_months", months)
		frappe.clear_cache(doctype="Hosting Settings")


class TestHostedRentalOrder(FakeSettingsMixin, FrappeTestCase):
	"""The whole way of a paid order: the conditions of the rental branch, the file attached to the order."""

	def setUp(self):
		from cryptography.hazmat.primitives.asymmetric import rsa

		self.key = key_xml(rsa.generate_private_key(public_exponent=65537, key_size=2048))
		self.originals = (licensing.license_version, licensing.license_key)
		licensing.license_version, licensing.license_key = (lambda: "7.4"), (lambda: self.key)
		before = {
			field: frappe.db.get_single_value("Hosting Settings", field)
			for field in ("enabled", "rental_months")
		}
		self.addCleanup(self.restore, before)
		self.ensure_fields()
		self.ensure_items()

	def tearDown(self):
		licensing.license_version, licensing.license_key = self.originals

	def restore(self, before):
		for field, value in before.items():
			frappe.db.set_single_value("Hosting Settings", field, value)
		frappe.clear_cache(doctype="Hosting Settings")

	def ensure_fields(self):
		"""The fields of the address of the server are made by the app in a later step; a test makes them when missing."""
		for fieldname, label in (
			("hosting_subdomain", "Hosting subdomain"),
			("hosting_org_name", "Hosting org"),
		):
			if frappe.get_meta("Sales Order").has_field(fieldname):
				continue
			field = frappe.get_doc(
				{
					"doctype": "Custom Field",
					"dt": "Sales Order",
					"fieldname": fieldname,
					"label": label,
					"fieldtype": "Data",
				}
			).insert(ignore_permissions=True)
			self.addCleanup(frappe.delete_doc, "Custom Field", field.name, force=True)
		frappe.clear_cache(doctype="Sales Order")

	def ensure_items(self):
		if not frappe.db.exists("Item Group", "All Item Groups") or not frappe.db.count("Company"):
			self.skipTest("the site has no ERPNext setup (a company, the item groups) to make an order in")
		for code in ("FD-RENT-SEAT", "FD-SEAT", "FD-DB-mysql", "FD-MOD-history"):
			if not frappe.db.exists("Item", code):
				frappe.get_doc(
					{
						"doctype": "Item",
						"item_code": code,
						"item_group": "All Item Groups",
						"stock_uom": "Nos",
						"is_stock_item": 0,
					}
				).insert(ignore_permissions=True)
				self.addCleanup(frappe.delete_doc, "Item", code, force=True)

	def make_order(self, items, subdomain=None, org_name=None):
		customer = frappe.get_all("Customer", limit=1, pluck="name")
		if not customer:
			doc = frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": "Rental Test Customer",
					"customer_type": "Company",
					"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}, "name"),
					"territory": frappe.db.get_value("Territory", {"is_group": 0}, "name"),
				}
			).insert(ignore_permissions=True)
			self.addCleanup(frappe.delete_doc, "Customer", doc.name, force=True)
			customer = [doc.name]
		delivery = frappe.utils.add_days(frappe.utils.nowdate(), 7)
		if subdomain and not frappe.db.exists("Hosted Domain", subdomain):
			# `hosting_subdomain` is a link to the reserved name (hosting/cart.py): the row must exist
			frappe.get_doc({"doctype": "Hosted Domain", "subdomain": subdomain, "status": "reserved"}).insert(
				ignore_permissions=True
			)
			self.addCleanup(frappe.delete_doc, "Hosted Domain", subdomain, force=True)
		order = frappe.get_doc(
			{
				"doctype": "Sales Order",
				"customer": customer[0],
				"delivery_date": delivery,
				"hosting_subdomain": subdomain,
				"hosting_org_name": org_name,
				"items": [
					{"item_code": code, "qty": qty, "rate": 1, "delivery_date": delivery}
					for code, qty in items
				],
			}
		)
		order.flags.ignore_mandatory = True
		order.insert(ignore_permissions=True)
		self.addCleanup(frappe.delete_doc, "Sales Order", order.name, force=True)
		return order

	def files(self, order):
		return frappe.get_all(
			"File",
			filters={"attached_to_doctype": "Sales Order", "attached_to_name": order.name},
			fields=["name", "file_name", "is_private"],
		)

	def licence(self, name):
		return parse(licensing.file_bytes(name))

	def test_a_paid_hosted_rental_gets_the_rental_licence_as_the_file_of_the_order(self):
		self.use_hosting(enabled=1, months=2)
		order = self.make_order([("FD-RENT-SEAT", 9), ("FD-DB-mysql", 1)], "acme-docs", "ТОВ Акме")
		before = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)

		name = licensing.issue_for_order(order.name)

		after = datetime.now(timezone.utc).replace(tzinfo=None)
		self.assertTrue(name)
		self.assertEqual(self.licence(name).findtext("l:Info/l:Localization", namespaces=NS), "uk-UA")
		self.assertEqual(self.licence(name).findtext("l:Info/l:LicenseOwner", namespaces=NS), "ТОВ Акме")
		file = frappe.get_doc("File", name)
		self.assertEqual((file.file_name, file.is_private), (licensing.LICENSE_FILE, 1))
		self.assertEqual(licensing.issued_file(order.name), name)  # what the hand-over will find
		root = self.licence(name)
		self.assertEqual(root.findtext("l:MaxUserAccounts", namespaces=NS), "9")
		self.assertEqual(root.findtext("l:Type", namespaces=NS), "FossDoc")
		self.assertEqual(root.findtext("l:Info/l:LicenseOwner", namespaces=NS), "ТОВ Акме")
		self.assertIsNone(root.find("l:Info/l:ExpireDateNotProlongable", NS))
		end = datetime.strptime(root.findtext("l:Info/l:ExpireDate", namespaces=NS), licensing.EXPIRE_FORMAT)
		# two months paid (the setting) and the buffer of one month: the licence ends three months after the payment
		self.assertGreaterEqual(end - licensing.relativedelta(months=3), before)
		self.assertLessEqual(end - licensing.relativedelta(months=3), after)

	def test_a_repeat_of_the_hook_gives_the_same_file_and_no_duplicate(self):
		self.use_hosting(enabled=1, months=2)
		order = self.make_order([("FD-RENT-SEAT", 3)], "acme-docs", "Acme")

		first = licensing.issue_for_order(order.name)
		content = frappe.get_doc("File", first).get_content()
		second = licensing.issue_for_order(order.name)
		third = licensing.issue_for_order(order.name)

		self.assertEqual((second, third), (first, first))
		# one file; Frappe adds a part of the hash to the name when the disk already holds a License.xml of another order
		(file,) = self.files(order)
		self.assertRegex(file.file_name, licensing.LICENSE_FILE_PATTERN)
		self.assertEqual(frappe.get_doc("File", second).get_content(), content)

	def test_the_term_comes_from_the_setting(self):
		self.use_hosting(enabled=1, months=5)
		order = self.make_order([("FD-RENT-SEAT", 3)], "acme-docs", "Acme")
		before = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)

		root = self.licence(licensing.issue_for_order(order.name))

		end = datetime.strptime(root.findtext("l:Info/l:ExpireDate", namespaces=NS), licensing.EXPIRE_FORMAT)
		self.assertTrue(
			before + timedelta(days=178) <= end <= before + timedelta(days=188)
		)  # five months and the buffer

	def test_the_owner_is_the_customer_when_the_order_has_no_name_of_the_organisation(self):
		self.use_hosting(enabled=1)
		order = self.make_order([("FD-RENT-SEAT", 3)], "acme-docs", None)

		root = self.licence(licensing.issue_for_order(order.name))

		self.assertEqual(
			root.findtext("l:Info/l:LicenseOwner", namespaces=NS), order.customer_name or order.customer
		)

	def test_an_old_rental_order_without_an_address_gets_no_licence_as_before(self):
		self.use_hosting(enabled=1)
		order = self.make_order([("FD-RENT-SEAT", 3)])

		self.assertIsNone(licensing.issue_for_order(order.name))
		self.assertEqual(self.files(order), [])

	def test_with_the_hosting_switched_off_a_rental_gets_no_licence_as_before(self):
		self.use_hosting(enabled=0)
		order = self.make_order([("FD-RENT-SEAT", 3)], "acme-docs", "Acme")

		self.assertIsNone(licensing.issue_for_order(order.name))
		self.assertEqual(self.files(order), [])

	def test_an_order_that_mixes_the_rental_with_licensed_lines_gets_no_licence(self):
		self.use_hosting(enabled=1)
		order = self.make_order([("FD-RENT-SEAT", 3), ("FD-SEAT", 2)], "acme-docs", "Acme")

		self.assertIsNone(licensing.issue_for_order(order.name))

	def test_a_purchase_order_is_a_purchase_licence_whatever_the_hosting_says(self):
		self.use_hosting(enabled=1)
		order = self.make_order([("FD-SEAT", 4), ("FD-MOD-history", 1)], "acme-docs", "Acme")

		root = self.licence(licensing.issue_for_order(order.name))

		self.assertEqual(root.findtext("l:MaxUserAccounts", namespaces=NS), "4")
		self.assertIsNone(root.find("l:Info/l:ExpireDate", NS))
		self.assertEqual(root.findtext("l:Info/l:LicenseOwner", namespaces=NS), order.customer_name)

	def test_without_the_key_a_hosted_rental_has_no_licence(self):
		self.use_hosting(enabled=1)
		licensing.license_key = lambda: ""
		order = self.make_order([("FD-RENT-SEAT", 3)], "acme-docs", "Acme")

		self.assertIsNone(licensing.issue_for_order(order.name))

	def test_the_terms_of_the_order_name_the_users_and_not_the_whole_list_of_modules(self):
		use_language(self, "uk")
		self.use_hosting(enabled=1)
		order = self.make_order([("FD-RENT-SEAT", 3)], "acme-docs", "Acme")

		licensing.issue_for_order(order.name)

		terms = frappe.db.get_value("Sales Order", order.name, "terms")
		self.assertIn("Користувачів: 3", terms)
		self.assertNotIn("Модулі", terms)


class TestRentalMonthsSetting(FakeSettingsMixin, FrappeTestCase):
	def setUp(self):
		before = frappe.db.get_single_value("Hosting Settings", "rental_months")
		self.addCleanup(self.restore, before)

	def restore(self, before):
		frappe.db.set_single_value("Hosting Settings", "rental_months", before)
		frappe.clear_cache(doctype="Hosting Settings")

	def test_the_default_is_one_month(self):
		field = frappe.get_meta("Hosting Settings").get_field("rental_months")
		self.assertEqual((field.fieldtype, str(field.default)), ("Int", "1"))
		self.use_hosting(enabled=0, months=0)  # a value that was never set reads as the default of the plan
		from fossdoc_shop.hosting import store

		self.assertEqual(store.settings()["rental_months"], 1)

	def test_a_term_below_one_month_is_refused_and_a_valid_one_is_kept(self):
		for bad in (-3, 37, 1000):
			doc = frappe.get_doc("Hosting Settings")
			doc.rental_months = bad
			with self.assertRaises(frappe.ValidationError):
				doc.save(ignore_permissions=True)

		doc = frappe.get_doc("Hosting Settings")
		doc.rental_months = 3
		doc.save(ignore_permissions=True)
		frappe.clear_cache(doctype="Hosting Settings")
		from fossdoc_shop.hosting import store

		self.assertEqual(store.settings()["rental_months"], 3)

	def test_the_field_is_on_the_web_form_of_the_settings_with_a_plain_description(self):
		field = frappe.get_meta("Hosting Settings").get_field("rental_months")
		self.assertEqual(field.label, "Paid period, months")
		self.assertNotIn("frappe", (field.description or "").lower())
