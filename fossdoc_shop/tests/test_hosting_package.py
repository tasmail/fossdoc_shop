"""The package of a hand-over (plan 4.3): the names, the sizes, the init file byte for byte, the values of the workflow.
Pure Python: it needs no site."""

import hashlib
import json
import unittest

from fossdoc_shop.hosting import package, transport

LICENCE = b"\xef\xbb\xbf<License>x</License>"
EMAIL = "owner.name+tag@example.org"


def build(**changes):
	values = {
		"order_ref": "SAL-ORD-1",
		"subdomain": "acme-docs",
		"org_name": "ТОВ «Ромашка»",
		"admin_email": EMAIL,
		"licence": LICENCE,
		"host": "node1",
	}
	return package.build_package(**{**values, **changes})


class TestNames(unittest.TestCase):
	def test_the_licence_name_is_the_name_the_prefix_and_twelve_hex_of_its_sha256(self):
		made = build()

		self.assertEqual(made.licence_name, f"l-acme-docs-{hashlib.sha256(LICENCE).hexdigest()[:12]}.xml")
		self.assertRegex(made.licence_name, package.FILE_NAME.pattern)

	def test_the_names_do_not_change_between_calls_and_follow_the_bytes(self):
		self.assertEqual(build().licence_name, build().licence_name)
		self.assertNotEqual(build().licence_name, build(licence=LICENCE + b" ").licence_name)

	def test_the_init_file_is_the_domain_with_json(self):
		self.assertEqual(build().init_name, "acme-docs.fossdoc.com.json")

	def test_every_name_of_the_longest_subdomain_still_fits_the_rule_of_the_host(self):
		made = build(subdomain="a" * 5 + "-" + "b" * 46)  # 52 characters
		for name in made.files():
			self.assertRegex(name, package.FILE_NAME.pattern)
			self.assertLessEqual(len(name), 100)


class TestInitFile(unittest.TestCase):
	def test_the_file_has_exactly_the_two_keys_in_utf8_without_a_byte_order_mark(self):
		made = build()

		self.assertEqual(
			made.init,
			'{"org_name": "ТОВ \\"Ромашка\\"", "admin_email": "owner.name+tag@example.org"}'.encode(),
		)
		self.assertFalse(made.init.startswith(b"\xef\xbb\xbf"))
		self.assertEqual(sorted(json.loads(made.init)), ["admin_email", "org_name"])

	def test_the_organisation_is_normalised_to_nfc_and_the_typographic_marks_of_the_plan(self):
		made = build(org_name="Café ’Лисиця’")  # e + combining acute; typographic apostrophes

		self.assertEqual(json.loads(made.init)["org_name"], "Café 'Лисиця'")

	def test_an_organisation_that_the_host_would_refuse_is_refused_here_with_a_code(self):
		for bad in ("", "A", "a" * 101, "12345", " Acme", "Acme ", "Ac  me", "Acme\n", "Acme😀", "Acme <b>"):
			with self.subTest(bad), self.assertRaises(package.PackageError) as caught:
				build(org_name=bad)
			self.assertEqual(caught.exception.code, "org_name")

	def test_an_address_outside_the_server_rules_is_refused_with_a_code_and_never_quoted(self):
		for bad in (
			"",
			"no-at.example.org",
			"a@b@example.org",
			"Name <a@example.org>",
			"a@example.org\n",
			".a@example.org",
			"a..b@example.org",
			"a@example",
			"ü@example.org",
			"a" * 255 + "@example.org",
		):
			with self.subTest(bad[:20]), self.assertRaises(package.PackageError) as caught:
				build(admin_email=bad)
			self.assertEqual(caught.exception.code, "admin_email")
			self.assertNotIn("@", str(caught.exception))

	def test_the_longest_valid_address_and_the_longest_name_are_accepted(self):
		local = "a" * 64
		domain = "d" * 60 + ".org"  # the domain rules of the server allow 64 characters
		address = f"{local}@{domain}"
		self.assertLessEqual(len(address), 254)
		self.assertEqual(json.loads(build(admin_email=address).init)["admin_email"], address)
		self.assertEqual(len(json.loads(build(org_name="x" * 100).init)["org_name"]), 100)

	def test_the_size_limits_are_the_ones_of_the_host(self):
		with self.assertRaises(package.PackageError) as caught:
			build(licence=b"x" * (package.MAX_LICENCE + 1))
		self.assertEqual(caught.exception.code, "size")
		self.assertEqual(len(build(licence=b"x" * package.MAX_LICENCE).licence), package.MAX_LICENCE)
		with self.assertRaises(package.PackageError):
			build(licence=b"")
		self.assertLessEqual(len(build(org_name="я" * 100).init), package.MAX_INIT)


class TestSubdomainAndAction(unittest.TestCase):
	def test_a_name_that_breaks_the_rules_is_refused(self):
		for bad in ("Acme-docs", "abc", "www", "acme.docs", "-acme-", "acme\n"):
			with self.subTest(bad), self.assertRaises(package.PackageError) as caught:
				build(subdomain=bad)
			self.assertEqual(caught.exception.code, "subdomain")

	def test_a_new_name_is_deployed_with_both_files_and_a_known_name_only_gets_the_licence(self):
		deploy = build()
		update = build(new_name=False, org_name="", admin_email="")

		self.assertEqual(
			(deploy.action, sorted(deploy.inputs())),
			(
				"deploy",
				sorted(
					[
						"action",
						"host",
						"subdomain",
						"licence_file",
						"init_file",
						"confirm",
						"confirm_domain",
						"order_ref",
					]
				),
			),
		)
		self.assertEqual((update.action, update.init_name, update.init), ("update-licence", None, None))
		self.assertNotIn("init_file", update.inputs())
		self.assertEqual(list(update.files()), [update.licence_name])


class TestWhatIsNeverShown(unittest.TestCase):
	def test_the_inputs_and_the_commands_hold_names_and_words_only(self):
		made = build()
		shown = json.dumps(made.inputs()) + "\n".join(made.commands()) + repr(made)

		self.assertNotIn(EMAIL, shown)
		self.assertNotIn("Ромашка", shown)
		self.assertNotIn("License", shown)
		self.assertNotIn("<", shown)
		self.assertEqual(made.inputs()["confirm"], "acme-docs.fossdoc.com")
		self.assertEqual(made.inputs()["confirm_domain"], "acme-docs.fossdoc.com")
		self.assertEqual(made.inputs()["order_ref"], "SAL-ORD-1")

	def test_the_owner_is_told_the_modes_of_the_files_and_of_the_inbox(self):
		self.assertIn("chmod 600", package.FILE_MODE_NOTE)
		self.assertIn("0700", package.FILE_MODE_NOTE)
		self.assertIn("644", package.FILE_MODE_NOTE)

	def test_the_commands_copy_set_the_modes_and_name_the_workflow(self):
		made = build()
		mkdir, scp, ssh, workflow = made.commands()

		# the files wait in a directory of mode 0700 until they are 600: scp alone would leave the e-mail at mode 644
		self.assertIn("mkdir -p -m 0700 fd-incoming", mkdir)
		self.assertTrue(scp.startswith("scp ") and made.licence_name in scp and made.init_name in scp)
		self.assertIn(":fd-incoming/", scp)
		self.assertNotIn("/srv/fossdoc/inbox", scp)
		self.assertLess(ssh.index("chmod 600"), ssh.index("mv "))
		self.assertIn("chmod 0700 /srv/fossdoc/inbox", ssh)
		self.assertIn("-f action=deploy", workflow)
		self.assertIn("-f subdomain=acme-docs", workflow)

	def test_a_host_that_is_not_a_plain_name_is_not_put_into_a_command(self):
		self.assertIn("<host>", build(host="x; rm -rf /").commands()[0])
		self.assertIn("<host>", build(host="").commands()[0])


class TestManualTransport(unittest.TestCase):
	def test_the_manual_transport_sends_nothing_and_asks_the_owner(self):
		manual = transport.ManualTransport()
		made = build()

		self.assertTrue(manual.prepare(made).ok)
		self.assertTrue(manual.launch(made).ok)
		self.assertEqual(manual.status(made).kind, transport.UNKNOWN)
		self.assertFalse(manual.launches)

	def test_the_setting_chooses_the_transport_and_an_unknown_one_falls_back_to_manual_with_a_flag(self):
		chosen, fallback = transport.get_transport("manual")
		self.assertEqual((chosen.name, fallback), ("manual", False))
		chosen, fallback = transport.get_transport("automatic")
		self.assertEqual((chosen.name, fallback), ("manual", True))
