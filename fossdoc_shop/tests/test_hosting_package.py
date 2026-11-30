"""The package of a hand-over (plan 4.3): the names, the sizes, the init file byte for byte, the values of the workflow.
Pure Python: it needs no site."""

import hashlib
import json
import unittest

from fossdoc_shop.hosting import package, transport

LICENCE = b'\xef\xbb\xbf<License xmlns="urn:x"><Info><LicenseOwner>Acme</LicenseOwner></Info><Secret>x</Secret></License>'
IMAGE = "a" * 40
WEB = "0123456789abcdef" * 2 + "01234567"
EMAIL = "owner.name+tag@example.org"


def build(**changes):
	values = {
		"order_ref": "SAL-ORD-1",
		"subdomain": "acme-docs",
		"org_name": "ТОВ «Ромашка»",
		"admin_email": EMAIL,
		"licence": LICENCE,
		"host": "node1",
		"image_tag": IMAGE,
		"web_tag": WEB,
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
	def test_the_file_has_exactly_the_one_key_the_host_reads_in_utf8_without_a_byte_order_mark(self):
		made = build()

		self.assertEqual(made.init, b'{"admin_email": "owner.name+tag@example.org"}')
		self.assertFalse(made.init.startswith(b"\xef\xbb\xbf"))
		self.assertEqual(
			list(json.loads(made.init)), ["admin_email"]
		)  # org_name is ignored by the host: not sent

	def test_the_organisation_is_still_checked_because_it_is_the_licence_owner_but_is_in_no_file(self):
		made = build(org_name="Café ’Лисиця’")  # e + combining acute; typographic apostrophes

		self.assertNotIn("Лисиця".encode(), made.init)
		self.assertNotIn("Лисиця".encode(), made.licence)

	def test_an_organisation_that_the_host_would_refuse_is_refused_here_with_a_code(self):
		for bad in ("", "A", "a" * 101, "12345", " Acme", "Acme ", "Ac  me", "Acme\n", "Acme😀", "Acme <b>"):
			with self.subTest(bad), self.assertRaises(package.PackageError) as caught:
				build(org_name=bad)
			self.assertEqual(caught.exception.code, "org_name")

	def test_a_licence_whose_owner_the_host_would_refuse_for_the_department_is_refused_here(self):
		def licence(owner):
			return f"<License><Info><LicenseOwner>{owner}</LicenseOwner></Info></License>".encode()

		for bad in (
			b"not xml",
			b"<License/>",
			licence(""),
			licence("A"),
			licence("x" * 101),
			licence("a\u0085b"),
			licence("a\u200bb"),
		):
			with self.subTest(bad[:30]), self.assertRaises(package.PackageError) as caught:
				build(licence=bad)
			self.assertEqual(caught.exception.code, "licence_owner")
		self.assertEqual(build(licence=licence("Ab")).department, "Ab")
		self.assertEqual(build().department, "Acme")
		# an extension has no department step: the owner is not asked
		self.assertIsNone(build(licence=b"<License/>", new_name=False).init)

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
		self.assertTrue(build(org_name="x" * 100).init)

	def test_the_size_limits_are_the_ones_of_the_host(self):
		with self.assertRaises(package.PackageError) as caught:
			build(licence=b"x" * (package.MAX_LICENCE + 1))
		self.assertEqual(caught.exception.code, "size")
		self.assertEqual(len(build(licence=LICENCE.ljust(package.MAX_LICENCE)).licence), package.MAX_LICENCE)
		with self.assertRaises(package.PackageError):
			build(licence=b"")
		self.assertLessEqual(len(build().init), package.MAX_INIT)


class TestSubdomainAndAction(unittest.TestCase):
	def test_a_name_that_breaks_the_rules_is_refused(self):
		for bad in ("Acme-docs", "abc", "www", "acme.docs", "-acme-", "acme\n"):
			with self.subTest(bad), self.assertRaises(package.PackageError) as caught:
				build(subdomain=bad)
			self.assertEqual(caught.exception.code, "subdomain")


class TestInputs(unittest.TestCase):
	def test_a_new_server_is_a_deploy_with_exactly_the_inputs_that_the_workflow_has(self):
		made = build()

		self.assertEqual(
			made.inputs(),
			{
				"action": "deploy",
				"domain": "acme-docs.fossdoc.com",
				"licence_file": made.licence_name,
				"image_tag": IMAGE,
				"web_tag": WEB,
			},
		)
		self.assertEqual((made.extension, made.missing_tags()), (False, []))
		self.assertEqual([made.init_name], [n for n in made.files() if n.endswith(".json")])

	def test_no_input_that_the_host_does_not_have_and_no_confirm_domain_for_a_deploy(self):
		for made in (build(), build(new_name=False), build(image_tag="", web_tag="")):
			with self.subTest(made.extension):
				self.assertLessEqual(
					set(made.inputs()), {"action", "domain", "licence_file", "image_tag", "web_tag", "debug"}
				)
				for gone in ("host", "subdomain", "init_file", "confirm", "order_ref", "confirm_domain"):
					self.assertNotIn(gone, made.inputs())
				self.assertNotIn("confirm_domain", " ".join(made.commands()))
				self.assertNotIn("update-licence", json.dumps(made.inputs()) + " ".join(made.commands()))
				self.assertEqual(made.action, "deploy")

	def test_an_extension_is_a_deploy_of_the_new_licence_file_alone_and_keeps_the_tags_of_the_server(self):
		made = build(new_name=False, org_name="", admin_email="")

		self.assertEqual((made.action, made.extension), ("deploy", True))
		self.assertEqual(
			(made.init_name, made.init), (None, None)
		)  # the host refuses an init file of a live tenant
		self.assertEqual(list(made.files()), [made.licence_name])
		self.assertEqual(made.inputs()["licence_file"], made.licence_name)
		# never the tags of the settings: new tags would update the server that runs
		self.assertEqual(made.inputs()["image_tag"], package.CURRENT_IMAGE_TAG)
		self.assertEqual(made.inputs()["web_tag"], package.CURRENT_WEB_TAG)
		self.assertNotIn(IMAGE, " ".join(made.commands()))
		self.assertEqual(made.missing_tags(), [])
		self.assertNotIn("<", " ".join(made.commands()))  # a paste must not become a shell redirect

	def test_tags_that_are_missing_or_not_a_full_sha_give_no_command_and_are_named(self):
		cases = (
			("", "", ["image_tag", "web_tag"]),
			(IMAGE, "", ["web_tag"]),
			("", WEB, ["image_tag"]),
			(IMAGE[:39], WEB, ["image_tag"]),
			(IMAGE, WEB.upper(), ["web_tag"]),
			(IMAGE, " " + WEB[1:], ["web_tag"]),
			("g" * 40, WEB, ["image_tag"]),
		)
		for image, web, missing in cases:
			with self.subTest(image=image[:5], web=web[:5]):
				made = build(image_tag=image, web_tag=web)
				self.assertEqual(made.missing_tags(), missing)
				self.assertIsNone(made.workflow_command())
				self.assertEqual(len(made.commands()), 3)  # the copy only: no broken `gh workflow run`
				self.assertNotIn("gh workflow", " ".join(made.commands()))

	def test_the_tag_rule_is_the_guard_of_the_host(self):
		self.assertTrue(package.valid_tag("0" * 40))
		self.assertTrue(package.valid_tag("abcdef0123456789" * 2 + "abcdef01"))
		for bad in ("", None, 5, "0" * 39, "0" * 41, "A" * 40, "g" * 40, "0" * 39 + "\n", " " + "0" * 39):
			with self.subTest(bad):
				self.assertFalse(package.valid_tag(bad))


class TestWhatIsNeverShown(unittest.TestCase):
	def test_the_inputs_and_the_commands_hold_names_and_words_only(self):
		made = build()
		shown = json.dumps(made.inputs()) + "\n".join(made.commands()) + repr(made) + package.FILE_MODE_NOTE

		self.assertNotIn(EMAIL, shown)
		self.assertNotIn("Ромашка", shown)
		self.assertNotIn("License", shown)
		self.assertNotIn("Secret", shown)
		self.assertNotIn("<", shown)
		self.assertNotIn("password", shown.lower())
		self.assertNotIn("token", shown.lower())
		self.assertNotIn("@example", shown)

	def test_the_owner_is_told_the_owner_and_the_modes_of_the_host_not_the_old_scp_recipe(self):
		self.assertIn("-o runner -g runner -m 600", package.FILE_MODE_NOTE)
		self.assertIn("0700", package.FILE_MODE_NOTE)
		self.assertIn("sudo without a prompt", package.FILE_MODE_NOTE)
		self.assertNotIn("644", package.FILE_MODE_NOTE)
		self.assertNotIn("chmod 600", package.FILE_MODE_NOTE)

	def test_the_commands_stage_in_a_private_directory_then_install_as_the_host_example_and_start_the_run(
		self,
	):
		made = build()
		mkdir, scp, install, workflow = made.commands()

		# the directory is made private even when it exists already (mkdir -m only applies to a new one)
		self.assertIn("mkdir -p -m 0700 fd-incoming", mkdir)
		self.assertIn("chmod 0700 fd-incoming", mkdir)
		self.assertLess(mkdir.index("mkdir"), mkdir.index("chmod"))
		self.assertTrue(scp.startswith("scp ") and made.licence_name in scp and made.init_name in scp)
		self.assertIn(":fd-incoming/", scp)
		self.assertNotIn("/srv/fossdoc/inbox", scp)
		for name in (made.licence_name, made.init_name):
			self.assertIn(
				f"sudo install -o runner -g runner -m 600 {name} /srv/fossdoc/inbox/{name}", install
			)
		self.assertNotIn("chmod 0700 /srv/fossdoc/inbox", install)  # the inbox belongs to the host
		self.assertLess(install.index("sudo install"), install.index("rm -f"))
		self.assertEqual(
			workflow,
			f"gh workflow run deploy-tenant.yml -R tasmail/fossdoc-infra --ref main -f action=deploy "
			f"-f domain=acme-docs.fossdoc.com -f licence_file={made.licence_name} -f image_tag={IMAGE} -f web_tag={WEB}",
		)

	def test_an_extension_command_copies_one_file_and_names_the_placeholders_of_the_current_tags(self):
		made = build(new_name=False)
		*copy, workflow = made.commands()

		self.assertNotIn(".json", " ".join(copy))
		self.assertEqual(sum("sudo install" in line for line in copy), 1)
		self.assertIn(f"-f image_tag={package.CURRENT_IMAGE_TAG}", workflow)

	def test_a_host_that_is_not_a_plain_name_is_not_put_into_a_command(self):
		self.assertIn("<host>", build(host="x; rm -rf /").commands()[0])
		self.assertIn("<host>", build(host="").commands()[0])


class TestResultGuide(unittest.TestCase):
	def test_every_mark_of_the_owner_says_which_line_of_the_run_it_stands_for(self):
		guide = dict(package.RESULT_GUIDE)

		self.assertEqual(sorted(guide), ["done", "failed", "no RESULT line", "refused", "started"])
		self.assertIn("RESULT ok", guide["done"])
		self.assertIn("says refused", guide["refused"])
		self.assertIn("phase=-", guide["refused"])
		self.assertNotIn("or licence", guide["refused"])
		self.assertIn("guard", guide["no RESULT line"])
		self.assertIn("summary mail", guide["no RESULT line"])
		self.assertIn("nothing was changed", guide["refused"])
		self.assertIn("says failed", guide["failed"])
		self.assertTrue(any("RESULT (ok|refused|failed) action=" in line for line in package.FOLLOW_COMMANDS))
		self.assertFalse(any("grep 'RESULT '" in line for line in package.FOLLOW_COMMANDS))
		self.assertTrue(all("-R tasmail/fossdoc-infra" in line for line in package.FOLLOW_COMMANDS))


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
