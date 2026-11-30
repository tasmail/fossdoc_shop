"""The hosting rules for a tenant name, an organisation name and an e-mail. No Frappe site is needed."""

import hashlib
import unittest

from fossdoc_shop.hosting import validate as v
from fossdoc_shop.tests import hosting_vectors as vectors


def pinned(test, path, pin):
	"""The copy of a host file is the one that the pin names and says where it came from (the sync check)."""
	test.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), pin.read_text().split()[0])
	test.assertTrue(path.read_text(encoding="utf-8").startswith(vectors.SOURCE_HEADER))


class TestVectorFiles(unittest.TestCase):
	def test_the_supplement_says_it_is_not_the_source_and_every_line_cites_a_rule(self):
		text = vectors.SHOP.read_text(encoding="utf-8")
		self.assertTrue(text.startswith("# Shop supplement to the host vector. NOT the source of truth."))
		rows = vectors.read_names(vectors.SHOP)
		self.assertGreater(len(rows), 80)
		for number, _domain, _rule, comment in rows:
			self.assertRegex(comment, r"^# section 4 rule \d", f"line {number} has no rule comment")

	def test_the_supplement_passes_the_checks_and_cites_the_rule_each_line_expects(self):
		vectors.check_file(self, vectors.SHOP, cited=True)

	def test_the_host_domain_file_is_pinned_and_every_line_agrees_with_the_validator(self):
		pinned(self, vectors.HOST, vectors.HOST_PIN)
		rows = vectors.check_file(self, vectors.HOST)
		self.assertGreater(len(rows), 200)

	def test_the_supplement_agrees_with_the_host_file_on_every_domain_they_share(self):
		host = {d: r for _n, d, r, _c in vectors.read_names(vectors.HOST)}
		shared = 0
		for number, domain, rule, _comment in vectors.read_names(vectors.SHOP):
			if domain in host:
				shared += 1
				self.assertEqual(host[domain], rule, f"supplement line {number} differs from the host")
		self.assertGreater(shared, 0)

	def test_every_reserved_and_forbidden_name_has_a_line_in_the_host_file(self):
		host = {d: r for _n, d, r, _c in vectors.read_names(vectors.HOST)}
		for name in v.RESERVED_NAMES:
			self.assertEqual(host.get(f"{name}.fossdoc.com"), 6, name)
		for name in v.FORBIDDEN_FIRST_LABELS:
			self.assertIn(host.get(f"{name}.fossdoc.com", host.get(f"{name}.example.com")), (7, 8), name)
			self.assertIn(7, {r for d, r in host.items() if d.split(".")[0] == name}, name)

	def test_the_host_init_file_is_pinned(self):
		pinned(self, vectors.HOST_INIT, vectors.HOST_INIT_PIN)

	def test_every_subdomain_line_of_the_host_init_file(self):
		rows = vectors.read_section(vectors.HOST_INIT, "subdomain")
		self.assertGreater(len(rows), 50)
		for number, value, rule, _comment in rows:
			expected = int(rule) if rule is not None else None
			self.assertEqual(v.subdomain_rule(value), expected, f"[subdomain] line {number}: {value!r}")
		self.assertEqual({int(r) for _n, _v, r, _c in rows if r}, {0, 1, 2, 3, 5, 6, 7, 8})

	def test_every_org_name_line_of_the_host_init_file_as_typed(self):
		rows = vectors.read_section(vectors.HOST_INIT, "org_name")
		self.assertGreater(len(rows), 80)
		for number, value, rule, _comment in rows:
			expected = int(rule) if rule is not None else None
			self.assertEqual(v.org_name_rule(value), expected, f"[org_name] line {number}: {value!r}")
		self.assertEqual({int(r) for _n, _v, r, _c in rows if r}, set(range(1, 9)))

	def test_what_the_shop_normalises_is_the_only_difference_from_the_host_org_name_lines(self):
		# the host checks the value as it is sent; the shop first turns typographic apostrophes and quotes into the ones
		# of the set, composes to NFC and shows the customer the result, so a line may pass after the shop's step
		changed = []
		for number, value, rule, _comment in vectors.read_section(vectors.HOST_INIT, "org_name"):
			after = v.org_name_rule(v.normalise_org_name(value))
			if after != (int(rule) if rule is not None else None):
				changed.append(number)
				self.assertNotEqual(v.normalise_org_name(value), value, f"[org_name] line {number}")
		self.assertTrue(changed)  # the grave accent, the guillemets and the decomposed letters

	def test_every_email_line_of_the_host_init_file(self):
		rows = vectors.read_section(vectors.HOST_INIT, "email")
		self.assertGreater(len(rows), 100)
		for number, value, rule, _comment in rows:
			self.assertEqual(v.admin_email_rule(value), rule, f"[email] line {number}: {value!r}")
			self.assertEqual(v.admin_email_valid(value), rule is None)
		ids = {r for _n, _v, r, _c in rows if r}
		self.assertEqual(ids, {"1", "2", "3", "4", "5", "6", "7", "8.1", "8.2", "8.3", "8.4", "8.5"})

	def test_the_reader_expands_the_escapes_of_the_host_reader(self):
		self.assertEqual(vectors.expand("a\\n\\r\\t\\\\b"), "a\n\r\t\\b")
		self.assertEqual(vectors.expand("\\x20\\u00e9\\U0001f600"), " \u00e9\U0001f600")
		self.assertEqual(vectors.expand("\\xc3\\xa9"), "\u00e9")  # raw bytes that are UTF-8 together
		self.assertEqual(vectors.expand("\\xff"), "\udcff")  # a raw byte that is not: a lone surrogate
		for bad in ("\\z", "\\ud800", "\\x1"):
			with self.assertRaises(ValueError):
				vectors.expand(bad)


class TestSubdomain(unittest.TestCase):
	def test_the_name_is_checked_as_the_first_label_of_the_platform_domain(self):
		self.assertIsNone(v.subdomain_rule("acme1"))
		self.assertEqual(v.subdomain_rule("acme"), 8)
		self.assertEqual(v.subdomain_rule("www"), 6)
		self.assertEqual(v.subdomain_rule("web"), 7)
		self.assertEqual(v.subdomain_rule("Acme1"), 1)
		self.assertEqual(v.subdomain_rule("-acme1"), 3)
		self.assertEqual(v.subdomain_rule("acme1\n"), 1)
		self.assertEqual(v.subdomain_rule("ab--cdef"), 5)
		self.assertIsNone(v.subdomain_rule("xn--abcd"))

	def test_the_name_is_one_label(self):
		self.assertEqual(v.subdomain_rule("a.bcdefg"), v.NOT_ONE_LABEL)
		self.assertEqual(v.subdomain_rule("abcde."), v.NOT_ONE_LABEL)

	def test_52_characters_are_the_most_for_the_platform_zone(self):
		self.assertTrue(v.is_valid_subdomain("a" * 52))
		self.assertEqual(v.subdomain_rule("a" * 53), 2)
		self.assertEqual(v.subdomain_rule("a" * 64), 2)
		self.assertEqual(len(v.derived_domain("a" * 52)), 64)

	def test_at_least_five_characters(self):
		self.assertEqual(v.subdomain_rule("abcd"), 8)
		self.assertIsNone(v.subdomain_rule("abcde"))
		self.assertIsNone(v.subdomain_rule("a-b-c"))

	def test_an_empty_value_and_a_non_string_are_refused(self):
		self.assertIsNotNone(v.subdomain_rule(""))
		self.assertIsNotNone(v.subdomain_rule(None))
		self.assertIsNotNone(v.subdomain_rule(12345))

	def test_non_ascii_and_a_full_width_look_alike_are_refused(self):
		for name in ("абвгд", "acm\u00e91", "ａｂｃｄｅ", "abcde\u200b"):
			self.assertEqual(v.subdomain_rule(name), 1, name)

	def test_a_name_that_is_not_in_nfc_is_refused_not_composed(self):
		self.assertEqual(v.subdomain_rule("cafe\u0301x"), 1)

	def test_the_reserved_list_is_the_one_of_the_document(self):
		self.assertEqual(
			set(v.RESERVED_NAMES),
			{
				"www",
				"shop",
				"qa",
				"staging",
				"mail",
				"docs",
				"api",
				"admin",
				"mx",
				"smtp",
				"imap",
				"git",
				"ns1",
				"ns2",
				"status",
			},
		)
		self.assertEqual(
			set(v.FORBIDDEN_FIRST_LABELS),
			{
				"mysql",
				"server",
				"web",
				"mailrelay",
				"iiop-gateway",
				"iiop-upstream",
				"edge",
				"localhost",
				"fossdoc-mysql",
			},
		)


class TestOrgName(unittest.TestCase):
	def check(self, value):
		return v.org_name_problem(v.normalise_org_name(value))

	def test_names_of_any_script_digits_and_the_allowed_marks_pass(self):
		for name in (
			"Фосс-Он-Лайн",
			'ТОВ "Ромашка" & Co.',
			"Acme (UK), ltd/branch №5",
			"东京株式会社",
			"Ab",
			"O'Brien",
			"A1",
			"x" * 100,
			"Кафе «У Івана»",
		):
			self.assertIsNone(self.check(name), name)

	def test_typographic_apostrophes_and_quotes_are_normalised_for_the_customer(self):
		self.assertEqual(v.normalise_org_name("Мар’яна"), "Мар'яна")
		self.assertEqual(v.normalise_org_name("Марʼяна"), "Мар'яна")
		self.assertEqual(v.normalise_org_name("Мар`яна"), "Мар'яна")
		for mark in ("\u2018", "\u201b", "\u2032"):
			self.assertEqual(v.normalise_org_name(f"Мар{mark}яна"), "Мар'яна", mark)
		self.assertEqual(v.normalise_org_name("«Ромашка»"), '"Ромашка"')
		self.assertEqual(v.normalise_org_name("„Ромашка“ ”x”"), '"Ромашка" "x"')

	def test_the_normalised_marks_are_valid_and_the_raw_ones_are_not(self):
		self.assertIsNone(self.check("Мар’яна"))
		self.assertEqual(v.org_name_problem("Мар’яна"), v.ORG_CHARACTERS)
		self.assertEqual(v.org_name_problem("«x»"), v.ORG_CHARACTERS)

	def test_the_text_is_composed_to_nfc_before_the_check(self):
		decomposed = "\u0418\u0306 Y"  # U+0418 U+0306 composes to U+0419
		self.assertEqual(v.normalise_org_name(decomposed), "\u0419 Y")
		self.assertIsNone(self.check(decomposed))
		self.assertEqual(v.org_name_problem(decomposed), v.ORG_CHARACTERS)  # not NFC as it stands

	def test_length_two_to_one_hundred(self):
		self.assertEqual(self.check("A"), v.ORG_LENGTH)
		self.assertEqual(self.check(""), v.ORG_LENGTH)
		self.assertEqual(self.check("x" * 101), v.ORG_LENGTH)

	def test_a_character_outside_the_bmp_is_refused(self):
		self.assertEqual(self.check("Acme \U0001d400"), v.ORG_BMP)
		self.assertEqual(self.check("Acme \U0001f600"), v.ORG_BMP)

	def test_characters_outside_the_set_are_refused(self):
		for name in (
			"Acme!",
			"Acme_1",
			"a@b",
			"Acme;x",
			"Acme\n",
			"Acme\tx",
			"Acme\u202e",
			"Acme\u200b",
			"A<b>",
			"Acme\x00",
		):
			self.assertEqual(self.check(name), v.ORG_CHARACTERS, repr(name))

	def test_a_nonbreaking_space_is_not_the_space_of_the_set(self):
		self.assertEqual(self.check("Acme\u00a0Ltd"), v.ORG_CHARACTERS)

	def test_no_leading_trailing_or_double_space(self):
		for name in (" Acme", "Acme ", "Acme  Ltd"):
			self.assertEqual(self.check(name), v.ORG_SPACES, repr(name))

	def test_a_name_of_digits_only_is_refused(self):
		self.assertEqual(self.check("12345"), v.ORG_DIGITS)
		self.assertIsNone(self.check("12345 a"))

	def test_a_non_string_is_refused(self):
		self.assertIsNotNone(v.org_name_problem(None))


class TestAdminEmail(unittest.TestCase):
	def test_plain_addresses_pass(self):
		for value in (
			"buyer@customer.example",
			"A.b+tag%x_y-z@mail.example.org",
			"Upper.Case@customer.example",  # upper case in the local part is kept as typed
			"x@a.bc",
			"user@xn--80ak6aa92e.com",
		):
			self.assertTrue(v.admin_email_valid(value), value)

	def test_length_limits_64_and_254(self):
		self.assertTrue(v.admin_email_valid("a" * 64 + "@" + "b" * 50 + ".example"))
		self.assertFalse(v.admin_email_valid("a" * 65 + "@customer.example"))
		# the domain of an address is not held to the 64 of rule 2 (4.2, point 5): only 4 characters and the 254 of the
		# whole address limit it, so the host accepts 64 + 1 + 129 characters here
		self.assertTrue(v.admin_email_valid("a" * 64 + "@" + "b" * 57 + ".example"))
		self.assertTrue(v.admin_email_valid("a" * 64 + "@" + ".".join(["b" * 60] * 3) + ".com"))
		self.assertEqual(v.admin_email_rule("a@b.c"), "8.2")  # 3 characters
		self.assertIsNone(v.admin_email_rule("a@b.cd"))  # 4
		self.assertFalse(v.admin_email_valid("a" * 250 + "@b.cd"))  # 256 characters
		self.assertFalse(v.admin_email_valid("a" * 249 + "@b.cd"))  # 255 characters

	def test_dots_in_the_local_part(self):
		for value in (".a@customer.example", "a.@customer.example", "a..b@customer.example"):
			self.assertFalse(v.admin_email_valid(value), value)

	def test_display_name_brackets_comment_quoted_local_and_spaces_are_refused(self):
		for value in (
			"Name <a@customer.example>",
			"<a@customer.example>",
			"a@customer.example (comment)",
			'"a b"@customer.example',
			"a b@customer.example",
			"a@customer.example ",
			"a@customer.example\n",
			"a@@customer.example",
			"a@b@customer.example",
			"a,b@customer.example",
			"",
			"@customer.example",
			"a@",
		):
			self.assertFalse(v.admin_email_valid(value), repr(value))

	def test_the_domain_follows_rules_1_to_5_of_section_4(self):
		for value in (
			"a@Customer.example",  # rule 1: upper case
			"a@customer",  # rule 3: one label
			"a@customer.123",  # rule 4: the last label starts with a letter
			"a@ab--cd.example",  # rule 5
			"a@-x.example",  # rule 3
			"a@xn--p1ai",  # one label
			"a@127.0.0.1",  # rule 4
			"a@кастомер.укр",  # rule 1: punycode only
		):
			self.assertFalse(v.admin_email_valid(value), value)

	def test_rules_6_to_8_do_not_apply_to_a_mail_domain(self):
		self.assertTrue(v.admin_email_valid("a@mail.fossdoc.com"))
		self.assertTrue(v.admin_email_valid("a@ab.example.com"))

	def test_non_ascii_local_part_and_non_string_are_refused(self):
		self.assertFalse(v.admin_email_valid("юзер@customer.example"))
		self.assertFalse(v.admin_email_valid(None))

	def test_a_non_ascii_address_is_never_accepted_even_when_it_looks_ascii(self):
		self.assertFalse(v.admin_email_valid("ａ@customer.example"))
