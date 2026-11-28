"""The hosting rules for a tenant name, an organisation name and an e-mail. No Frappe site is needed."""

import hashlib
import unittest

from fossdoc_shop.hosting import validate as v
from fossdoc_shop.tests import hosting_vectors as vectors


class TestVectorFiles(unittest.TestCase):
	def test_the_temporary_file_says_it_is_temporary_and_every_line_cites_a_rule(self):
		text = vectors.TEMPORARY.read_text(encoding="utf-8")
		self.assertTrue(text.startswith("# TEMPORARY vector file"))
		rows = vectors.read_names(vectors.TEMPORARY)
		self.assertGreater(len(rows), 80)
		for number, _domain, _rule, comment in rows:
			self.assertRegex(comment, r"^# section 4 rule \d", f"line {number} has no rule comment")

	def test_every_line_of_the_temporary_file_gets_its_verdict_and_its_first_failing_rule(self):
		for number, domain, rule, _comment in vectors.read_names(vectors.TEMPORARY):
			self.assertEqual(v.domain_rule(domain), rule, f"line {number}: {domain!r}")

	def test_every_rule_of_section_4_has_a_line_and_the_file_has_valid_lines(self):
		rows = vectors.read_names(vectors.TEMPORARY)
		self.assertEqual({r for _n, _d, r, _c in rows if r}, {1, 2, 3, 4, 5, 6, 7, 8})
		self.assertTrue(any(r is None for _n, _d, r, _c in rows))

	def test_every_reserved_and_forbidden_name_has_a_line(self):
		domains = {d for _n, d, _r, _c in vectors.read_names(vectors.TEMPORARY)}
		for name in v.RESERVED_NAMES + v.FORBIDDEN_FIRST_LABELS:
			self.assertIn(f"{name}.fossdoc.com", domains)

	def test_the_host_file_when_it_exists_is_pinned_and_agrees_with_the_validator_and_the_temporary_file(
		self,
	):
		if not vectors.HOST.exists():
			self.skipTest(
				"prod/domain-vectors.txt of fossdoc-infra is not copied here yet (temporary vectors)"
			)
		pin = vectors.HOST_PIN.read_text().split()[0]
		self.assertEqual(hashlib.sha256(vectors.HOST.read_bytes()).hexdigest(), pin)
		self.assertTrue(
			vectors.HOST.read_text(encoding="utf-8").startswith("# source: tasmail/fossdoc-infra@")
		)
		host = vectors.read_names(vectors.HOST)
		self.assertGreater(len(host), 0)
		for number, domain, rule, _comment in host:
			self.assertEqual(v.domain_rule(domain), rule, f"host line {number}: {domain!r}")
		by_domain = {d: r for _n, d, r, _c in host}
		for number, domain, rule, _comment in vectors.read_names(vectors.TEMPORARY):
			if domain in by_domain:
				self.assertEqual(by_domain[domain], rule, f"temporary line {number} differs from the host")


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
		# the domain has at most 64 characters (rule 2), so 129 is the longest address that can pass
		self.assertTrue(v.admin_email_valid("a" * 64 + "@" + "b" * 56 + ".example"))
		self.assertFalse(v.admin_email_valid("a" * 64 + "@" + "b" * 57 + ".example"))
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
