"""Create the records that the app needs: the Letter Head, the print format of the offer and the Notification.

The texts of the templates live in `templates/` as the starting point. A record is created once; after that the
copy in the database belongs to the managers, who edit it in the desk (Notification, Print Format, Letter Head),
so a migration never overwrites it. `refresh_templates()` puts the texts of the app back on purpose.
"""

from pathlib import Path

import frappe

from fossdoc_shop.calculation import MARKER
from fossdoc_shop.payment import SUBJECT_MARK

TEMPLATES = Path(__file__).parent / "templates"
NOTIFICATION = MARKER
PRINT_FORMAT = "Комерційна пропозиція FossDoc"
LETTER_HEAD = "FossDoc"
PAYMENT_PRINT_FORMAT = "Підтвердження оплати FossDoc"
PAYMENT_NOTIFICATION = f"{SUBJECT_MARK} отримано"
MAIL_MARK = "fossdoc_shop"
LICENCE_MARK = "fossdoc-licence"  # in the letter of a payment since it carries the licence
TOPUP_MARK = "fossdoc-topup"  # in the letter of a calculation since it knows a quote of extra seats
NAMELOST_MARK = (
	"fossdoc-namelost"  # in the letter of a payment since it asks for another name when the name was lost
)
HOSTING_MARK = "fossdoc-hosting"  # in the letter of a payment since it knows the order of a rented server
HRYVNIA_MARK = "fossdoc-i18n"  # in the letters since they are translated (they replace the earlier ones once)
LATEFEE_MARK = "fossdoc-latefee"  # in the letter of a payment since it names the terms of the site (`add_agreement_paragraph`)
AGREEMENT = (
	f'{{# {LATEFEE_MARK} #}}<p style="margin:0 0 18px;font-size:13px">'
	'{{ _("Купуючи на сайті, Покупець автоматично погоджується з цими умовами.") }} '
	'<a href="{{ terms_url() }}">{{ _("Умови") }}</a></p>'
)
SIGNATURE = '<p style="margin:0">{{ _("З повагою,") }}'  # where the paragraph goes: before the signature of the letter


def read(name: str) -> str:
	return (TEMPLATES / name).read_text(encoding="utf-8")


def _save(doctype: str, name: str, values: dict, overwrite: bool):
	"""Create the record, or (only when told) replace its templates with the ones of the app."""
	if frappe.db.exists(doctype, name):
		if overwrite:
			doc = frappe.get_doc(doctype, name)
			doc.update(values)
			doc.save(ignore_permissions=True)
		return None
	doc = frappe.get_doc({"doctype": doctype, "name": name, **values})
	return doc


# ERPNext 16 makes these two at its install, the grey one as the default: nobody chose them.
STOCK_LETTER_HEADS = ("Company Letterhead", "Company Letterhead - Grey")


def ensure_letter_head(overwrite: bool = False):
	"""The header and the footer of the offer.

	The offer and the receipt are printed with the default letter head. A new letter head of the shop is the default
	when the site has none (Frappe does not make it so during an install or a migrate) and takes the default from a
	stock one of ERPNext; a default that somebody chose stays.
	"""
	values = {
		"letter_head_name": LETTER_HEAD,
		"source": "HTML",
		"content": read("letter_head_header.html"),
		"footer_source": "HTML",
		"footer": read("letter_head_footer.html"),
	}
	doc = _save("Letter Head", LETTER_HEAD, values, overwrite)
	if doc:
		if frappe.db.get_value("Letter Head", {"is_default": 1}, "name") in (None, *STOCK_LETTER_HEADS):
			doc.is_default = 1
		doc.insert(ignore_permissions=True)


def ensure_print_format(overwrite: bool = False):
	"""The commercial offer: the PDF that goes with the letter."""
	values = {
		"doc_type": "Communication",
		"module": "FossDoc Shop",
		"custom_format": 1,
		"print_format_type": "Jinja",
		"html": read("calculation_offer.html"),
		"disabled": 0,
		"standard": "No",
	}
	doc = _save("Print Format", PRINT_FORMAT, values, overwrite)
	if doc:
		doc.insert(ignore_permissions=True)


def ensure_downloads_group():
	"""The Item Group of the releases for download (the installers are attached to its Items)."""
	from fossdoc_shop.downloads import GROUP

	if not frappe.db.exists("Item Group", GROUP):
		frappe.get_doc(
			{
				"doctype": "Item Group",
				"item_group_name": GROUP,
				"parent_item_group": "All Item Groups",
				"is_group": 0,
			}
		).insert(ignore_permissions=True)


def ensure_calculation_mail(overwrite: bool = False):
	"""The Notification that mails a calculation to the visitor (the PDF offer is attached)."""
	# A letter of the dollar time has no mark of the hryvnia (a letter of the scripts of the site has no mark of
	# the app either): the letter and the offer are replaced once.
	message = (
		frappe.db.get_value("Notification", NOTIFICATION, "message")
		if frappe.db.exists("Notification", NOTIFICATION)
		else None
	)
	legacy = message is not None and any(
		mark not in message for mark in (MAIL_MARK, HRYVNIA_MARK, TOPUP_MARK)
	)
	overwrite = overwrite or bool(legacy)
	ensure_letter_head(overwrite)
	ensure_print_format(overwrite)
	values = {
		"subject": '{{ _("Розрахунок вартості") }} FossDoc',
		"document_type": "Communication",
		"event": "New",
		"channel": "Email",
		"enabled": 1,
		"condition": f'doc.content and doc.content.startswith("{MARKER}")',
		"message_type": "HTML",
		"message": read("calculation_mail.html"),
		"attach_print": 1,
		"print_format": PRINT_FORMAT,
	}
	doc = _save("Notification", NOTIFICATION, values, overwrite)
	if doc:
		doc.append("recipients", {"receiver_by_document_field": "sender", "cc": "{{ brand().cc }}"})
		doc.insert(ignore_permissions=True)


def ensure_payment_mail(overwrite: bool = False):
	"""The letter that a customer gets when an order is paid (with the PDF of the confirmation).

	The event is Custom: the Payment Request of the shop sends it itself when it books the payment.
	"""
	# A letter that was made before the licence went into it, or before the texts were translated, has not the
	# marks of these: the letter, the PDF and the letter head are replaced once.
	message = (
		frappe.db.get_value("Notification", PAYMENT_NOTIFICATION, "message")
		if frappe.db.exists("Notification", PAYMENT_NOTIFICATION)
		else None
	)
	legacy = message is not None and any(
		mark not in message for mark in (LICENCE_MARK, HRYVNIA_MARK, HOSTING_MARK, NAMELOST_MARK)
	)
	overwrite = overwrite or legacy
	ensure_letter_head(overwrite)
	pdf = {
		"doc_type": "Payment Request",
		"module": "FossDoc Shop",
		"custom_format": 1,
		"print_format_type": "Jinja",
		"html": read("payment_receipt.html"),
		"disabled": 0,
		"standard": "No",
	}
	doc = _save("Print Format", PAYMENT_PRINT_FORMAT, pdf, overwrite)
	if doc:
		doc.insert(ignore_permissions=True)
	values = {
		"subject": '{{ _("Оплату замовлення") }} {{ doc.reference_name }} {{ _("отримано") }}',
		"document_type": "Payment Request",
		"event": "Custom",
		"channel": "Email",
		"enabled": 1,
		"message_type": "HTML",
		"message": read("payment_mail.html"),
		"attach_print": 1,
		"print_format": PAYMENT_PRINT_FORMAT,
	}
	doc = _save("Notification", PAYMENT_NOTIFICATION, values, overwrite)
	if doc:
		doc.append("recipients", {"receiver_by_document_field": "email_to", "cc": "{{ brand().cc }}"})
		doc.insert(ignore_permissions=True)


def ensure_licence_updated_mail(overwrite: bool = False):
	"""The letter that says the licence of a rented server was updated (sent once by hosting/topup_mail.py after the run
	of the host succeeded). The event is Custom and it has no recipient: the shop sends it to the e-mail that the order
	froze. The managers edit the text in the desk; a migration keeps their copy."""
	from fossdoc_shop.hosting.topup_mail import NOTIFICATION

	values = {
		"subject": '{{ _("Ліцензію вашого сервера FossDoc оновлено") }}',
		"document_type": "Sales Order",
		"event": "Custom",
		"channel": "Email",
		"enabled": 1,
		"message_type": "HTML",
		"message": read("licence_updated_mail.html"),
		"attach_print": 0,
	}
	doc = _save("Notification", NOTIFICATION, values, overwrite)
	if doc:
		doc.insert(ignore_permissions=True)


def ensure_late_fee_item():
	"""The item of the fee of a late payment (hosting/reminders.py): a service, not stock, no price, not on the site. Its code is
	a neutral FD-SRV- line, so the plan and the licence of a rented server do not see it. Made once; idempotent."""
	from fossdoc_shop.hosting import cart

	if frappe.db.exists("Item", cart.LATE_FEE_ITEM):
		return
	group = frappe.db.get_value("Item", cart.RENTAL_ITEM, "item_group") or frappe.db.get_value(
		"Item Group", {"is_group": 0}, "name"
	)
	frappe.get_doc(
		{
			"doctype": "Item",
			"item_code": cart.LATE_FEE_ITEM,
			"item_name": cart.LATE_FEE_NAME,
			"item_group": group,
			"stock_uom": "Nos",
			"is_stock_item": 0,
			"is_sales_item": 1,
			"is_purchase_item": 0,
		}
	).insert(ignore_permissions=True)


def ensure_reminder_mails(overwrite: bool = False):
	"""The two letters of the payment reminders (sent by hosting/reminders.py to the e-mail that the order froze; the event is
	Custom and they have no recipient). The managers edit the texts in the desk; a migration keeps their copy."""
	from fossdoc_shop.hosting.reminders import FINAL_NOTIFICATION, REMINDER_NOTIFICATION

	for name, template in (
		(REMINDER_NOTIFICATION, "payment_reminder_mail.html"),
		(FINAL_NOTIFICATION, "payment_final_mail.html"),
	):
		values = {
			"subject": '{{ _("' + name + '") }}',
			"document_type": "Sales Order",
			"event": "Custom",
			"channel": "Email",
			"enabled": 1,
			"message_type": "HTML",
			"message": read(template),
			"attach_print": 0,
		}
		doc = _save("Notification", name, values, overwrite)
		if doc:
			doc.insert(ignore_permissions=True)


def add_agreement_paragraph():
	"""The paragraph "by buying on the site the Buyer agrees to these terms" in the payment letter of every order. Only while the
	payment reminders are on (the terms are then in force), and by a targeted insert: the letter, the letter head, the print format,
	`enabled` and the other texts stay what the managers made them. The old text of the letter is kept as a Comment of the
	Notification. A letter that has the mark is left alone."""
	from fossdoc_shop.hosting import store

	if not store.settings()["reminders"] or not frappe.db.exists("Notification", PAYMENT_NOTIFICATION):
		return
	message = frappe.db.get_value("Notification", PAYMENT_NOTIFICATION, "message") or ""
	if LATEFEE_MARK in message:
		return
	insert_agreement(message)


def insert_agreement(message: str) -> None:
	"""Put the paragraph into the payment letter `message` (the text now in the Notification), keeping the old text as a Comment."""
	if SIGNATURE in message:
		changed, note = message.replace(SIGNATURE, AGREEMENT + SIGNATURE, 1), "before the signature"
	elif "</div>" in message:  # a letter that a manager rewrote: before its last closing tag
		head, _closing, tail = message.rpartition("</div>")
		changed, note = (
			head + AGREEMENT + "</div>" + tail,
			"before the last closing tag (the signature was not found)",
		)
	else:
		changed, note = message + AGREEMENT, "at the end (the letter has no closing tag)"
	frappe.get_doc(
		{
			"doctype": "Comment",
			"comment_type": "Info",
			"reference_doctype": "Notification",
			"reference_name": PAYMENT_NOTIFICATION,
			"content": f"The paragraph of the terms was added {note}. The text of the letter before it:"
			f"<pre>{frappe.utils.escape_html(message)}</pre>",
		}
	).insert(ignore_permissions=True)
	frappe.db.set_value("Notification", PAYMENT_NOTIFICATION, "message", changed)


PORTAL_ROUTE = "/my-servers"
PORTAL_TITLE = "Мої сервери"
PORTAL_ROLE = "Customer"  # a logged-in customer of the portal; a guest does not have it


def ensure_portal_menu():
	"""The item "Мої сервери" in the menu of the customer portal (Portal Settings, the table `menu`: the supported place that
	Frappe renders as the left menu of every portal page). Made once: an item with the route is never made again or
	changed, so what the managers did with it (a title, off, deleted from the table and added elsewhere) stays. It starts
	enabled only when the hosting is on; `HostingSettings.on_update` follows the switch afterwards."""
	settings = frappe.get_doc("Portal Settings")
	if any(row.route == PORTAL_ROUTE for row in [*settings.get("menu"), *settings.get("custom_menu")]):
		return
	from fossdoc_shop.hosting import store

	settings.append(
		"menu",
		{
			"title": PORTAL_TITLE,
			"route": PORTAL_ROUTE,
			"enabled": 1 if store.settings()["enabled"] else 0,
			"reference_doctype": "Hosted Domain",  # a name that exists: Frappe drops items of a missing DocType
			"role": PORTAL_ROLE,
		},
	)
	settings.save(ignore_permissions=True)


def set_portal_menu_enabled(enabled: bool) -> None:
	"""The item follows the switch of the hosting (called when the switch is saved): off hides it, on shows it. A row that
	the managers removed is not made again here."""
	settings = frappe.get_doc("Portal Settings")
	rows = [row for row in [*settings.get("menu"), *settings.get("custom_menu")] if row.route == PORTAL_ROUTE]
	if rows and any(bool(row.enabled) != bool(enabled) for row in rows):
		for row in rows:
			row.enabled = 1 if enabled else 0
		settings.save(ignore_permissions=True)


def refresh_templates():
	"""Replace the letter, the offer and the letter head with the texts of the app (`bench execute`)."""
	ensure_calculation_mail(overwrite=True)
	# the paragraph of the terms that the switch of the reminders put into the payment letter stays; the two letters of the
	# reminders are not touched (the managers' texts of them stay)
	message = frappe.db.get_value("Notification", PAYMENT_NOTIFICATION, "message") or ""
	had_agreement = LATEFEE_MARK in message
	ensure_payment_mail(overwrite=True)
	if had_agreement:
		insert_agreement(frappe.db.get_value("Notification", PAYMENT_NOTIFICATION, "message") or "")
	ensure_licence_updated_mail(overwrite=True)
