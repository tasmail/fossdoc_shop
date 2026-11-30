"""M4c: the shop no longer knows the image tags of the hosting and no longer sends the "server is ready" mail (the hosting
mails the buyer itself). Removes what the earlier versions left on a site: the two tag values of Hosting Settings, the
Notification of the ready mail and the two custom fields of its state, and updates the sentence of the order-paid
mail that promised a letter from the shop. Idempotent."""

import frappe

NOTIFICATION = "Сервер FossDoc готовий"
OLD_SENTENCE = "Оплату отримано. Ваш сервер готується; ми надішлемо лист, коли він буде готовий."
NEW_SENTENCE = "Оплату отримано. Ваш сервер створюється; FossDoc надішле вам лист, коли він буде готовий."
FIELDS = ("hosting_ready_state", "hosting_ready_until")


def execute():
	frappe.db.delete("Singles", {"doctype": "Hosting Settings", "field": ["in", ("image_tag", "web_tag")]})
	if frappe.db.exists("Notification", NOTIFICATION):
		frappe.delete_doc("Notification", NOTIFICATION, ignore_permissions=True, force=True)
	for doctype in ("Sales Order", "Quotation"):
		for field in FIELDS:
			name = frappe.db.get_value("Custom Field", {"dt": doctype, "fieldname": field})
			if name:
				frappe.delete_doc("Custom Field", name, ignore_permissions=True, force=True)
	# the order-paid mail now says that FossDoc will write when the server is ready (the hosting mails the buyer)
	for name in frappe.get_all("Notification", pluck="name"):
		message = frappe.db.get_value("Notification", name, "message") or ""
		if OLD_SENTENCE in message:
			frappe.db.set_value("Notification", name, "message", message.replace(OLD_SENTENCE, NEW_SENTENCE))
	frappe.clear_cache(doctype="Hosting Settings")
