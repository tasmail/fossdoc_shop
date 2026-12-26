"""The shop's Ukrainian only fills gaps: no row may give a value for a text (with its context) that Frappe or ERPNext
already translate. A translation applies to the whole site, so an override would change the standard wording everywhere.
"""

import csv
import unittest
from pathlib import Path

import frappe
from babel.messages.pofile import read_po


def standard_uk():
	keys = set()
	for app in ("frappe", "erpnext"):
		with open(Path(frappe.get_app_path(app, "locale", "uk.po")), "rb") as handle:
			keys |= {
				f"{m.id}:{m.context}" if m.context else m.id
				for m in read_po(handle)
				if m.string and not m.fuzzy
			}
	return keys


@unittest.skipIf(frappe.__version__.startswith("15."), "the rule is set against the Frappe 16 catalogues")
class TestStandardTranslations(unittest.TestCase):
	def test_no_row_overrides_a_standard_translation(self):
		path = Path(frappe.get_app_path("fossdoc_shop", "translations", "uk.csv"))
		rows = list(csv.reader(path.open(encoding="utf-8"))) if path.exists() else []
		ours = {f"{r[0]}:{r[2]}" if len(r) > 2 and r[2] else r[0] for r in rows if r}
		self.assertFalse(ours & standard_uk(), sorted(ours & standard_uk()))

	def test_the_breadcrumb_words_are_translated_by_erpnext(self):
		self.assertLessEqual({"Orders", "Invoices", "Quotations"}, standard_uk())
