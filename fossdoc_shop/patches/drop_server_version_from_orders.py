"""The version of the server is a technical detail: the line "Версія сервера: N" (in the language of the order) that earlier
orders carry in their terms is taken out. Idempotent."""

import re

import frappe

LINE = re.compile(r"(<br>)?(Версія сервера|Версия сервера|Server version): [^<]*")


def execute():
	for name, terms in frappe.db.sql(
		"SELECT name, terms FROM `tabSales Order` WHERE terms LIKE %s OR terms LIKE %s OR terms LIKE %s",
		("%Версія сервера:%", "%Версия сервера:%", "%Server version:%"),
	):
		cleaned = LINE.sub("", terms or "")
		if cleaned != terms:
			frappe.db.set_value("Sales Order", name, "terms", cleaned, update_modified=False)
