"""The checks of a server name besides the shared rules: the reserved names and the live DNS check. No site and no
network: the resolver is a parameter."""

import socket
import unittest
from unittest.mock import patch

from fossdoc_shop.hosting import namecheck


class TestParse(unittest.TestCase):
	def test_the_names_of_the_setting_are_lower_cased_split_and_without_repeats(self):
		self.assertEqual(
			namecheck.parse_names("Forum, site-qa\n  billing \nbilling;x1"),
			("forum", "site-qa", "billing", "x1"),
		)
		self.assertEqual(namecheck.parse_names("-bad a.b ok"), ("ok",))

	def test_a_setting_that_was_never_saved_is_the_default_and_a_saved_empty_one_is_empty(self):
		self.assertEqual(namecheck.parse_names(None), ("forum", "site-qa"))
		self.assertEqual(namecheck.parse_names(""), ())
		self.assertEqual(namecheck.invalid_names("ok -bad a.b ünï"), ["-bad", "a.b", "ünï"])


class TestReserved(unittest.TestCase):
	def test_the_list_of_the_setting_and_the_names_of_the_hosting_are_both_reserved(self):
		extra = ("forum", "site-qa")

		for name in ("forum", "site-qa", "qa", "admin", "www", "status", "ns1"):
			self.assertTrue(namecheck.is_reserved(name, extra), name)
		self.assertFalse(namecheck.is_reserved("forum-x", extra))
		self.assertFalse(namecheck.is_reserved("acme-docs", extra))
		self.assertFalse(namecheck.is_reserved("forum", ()))  # the owner may take a name off the list

	def test_a_name_that_is_only_too_short_is_not_called_reserved(self):
		self.assertFalse(namecheck.is_reserved("abc"))


class TestLive(unittest.TestCase):
	def test_a_name_that_answers_is_taken_and_one_that_does_not_is_free(self):
		seen = []

		def resolver(domain):
			seen.append(domain)
			return namecheck.TAKEN if domain.startswith("busy") else namecheck.FREE

		self.assertEqual(namecheck.live("busy-one", resolver), namecheck.TAKEN)
		self.assertEqual(namecheck.live("acme-docs", resolver), namecheck.FREE)
		self.assertEqual(seen, ["busy-one.fossdoc.com", "acme-docs.fossdoc.com"])

	def test_an_answer_that_is_not_one_of_the_words_is_unknown_and_never_a_rejection(self):
		for answer in (None, "", "error", 5):
			self.assertEqual(namecheck.live("acme-docs", lambda domain, a=answer: a), namecheck.UNKNOWN)
		self.assertEqual(namecheck.check("acme-docs", (), lambda d: "boom"), namecheck.UNKNOWN)

	def test_check_orders_reserved_before_the_dns_and_asks_no_dns_for_a_reserved_name(self):
		calls = []

		def resolver(domain):
			calls.append(domain)
			return namecheck.FREE

		self.assertEqual(namecheck.check("forum", ("forum",), resolver), namecheck.RESERVED)
		self.assertEqual(namecheck.check("admin", (), resolver), namecheck.RESERVED)
		self.assertEqual(calls, [])
		self.assertEqual(namecheck.check("acme-docs", ("forum",), resolver), namecheck.OK)
		self.assertEqual(namecheck.check("acme-docs", (), lambda d: namecheck.TAKEN), namecheck.TAKEN)


class TestSystemResolver(unittest.TestCase):
	"""`lookup` with a fake `getaddrinfo`: the real network is never used."""

	def lookup(self, behaviour):
		with patch.object(socket, "getaddrinfo", behaviour):
			return namecheck.lookup("acme-docs.fossdoc.com")

	def test_an_address_means_taken_and_no_such_name_means_free(self):
		self.assertEqual(self.lookup(lambda *a, **k: [(2, 1, 6, "", ("1.2.3.4", 0))]), namecheck.TAKEN)

		def no_name(*a, **k):
			raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

		self.assertEqual(self.lookup(no_name), namecheck.FREE)

	def test_a_failure_of_the_lookup_is_unknown(self):
		def again(*a, **k):
			raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")

		def other(*a, **k):
			raise OSError("network is unreachable")

		self.assertEqual(self.lookup(again), namecheck.UNKNOWN)
		self.assertEqual(self.lookup(other), namecheck.UNKNOWN)

	def test_a_lookup_that_is_too_slow_is_unknown_and_does_not_wait_for_the_answer(self):
		import time

		def slow(*a, **k):
			time.sleep(1.0)
			return [("late",)]

		with patch.object(namecheck, "TIMEOUT_SECONDS", 0.05):
			started = time.monotonic()
			answer = self.lookup(slow)
		self.assertEqual(answer, namecheck.UNKNOWN)
		self.assertLess(time.monotonic() - started, 0.9)
