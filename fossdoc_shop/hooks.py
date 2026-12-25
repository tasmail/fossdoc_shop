app_name = "fossdoc_shop"
app_title = "FossDoc Shop"
app_publisher = "Andrii Tkachenko"
app_description = "FossDoc shop: calculation e-mail, commercial offer PDF and orders"
app_email = "foss@foss.ua"
app_license = "AGPL-3.0-or-later"
# installed after these: the classes and the endpoints of the shop replace theirs
required_apps = ["erpnext", "payments", "wayforpay", "webshop"]

jinja = {
	"methods": [
		"fossdoc_shop.calculation.parse_calculation",
		"fossdoc_shop.calculation.describe",
		"fossdoc_shop.calculation.money",
		"fossdoc_shop.branding.brand",
		"fossdoc_shop.branding.terms_url",
		"fossdoc_shop.licensing.license_info",
		"fossdoc_shop.downloads.download_links",
		"fossdoc_shop.payment.payment_order",
		"fossdoc_shop.hosting.topup_mail.licence_updated_info",
	]
}

after_install = [
	"fossdoc_shop.orders.ensure_item_fields",
	"fossdoc_shop.hosting.cart.ensure_fields",
	"fossdoc_shop.setup.ensure_calculation_mail",
	"fossdoc_shop.setup.ensure_payment_mail",
	"fossdoc_shop.setup.ensure_licence_updated_mail",
	"fossdoc_shop.setup.ensure_late_fee_item",
	"fossdoc_shop.setup.ensure_reminder_mails",
	"fossdoc_shop.setup.add_agreement_paragraph",
	"fossdoc_shop.setup.ensure_portal_menu",
]
# Before the patches of a migration: see wiki_role.
before_migrate = ["fossdoc_shop.wiki_role.keep_off_desk"]
after_migrate = [
	"fossdoc_shop.orders.ensure_item_fields",
	"fossdoc_shop.hosting.cart.ensure_fields",
	"fossdoc_shop.setup.ensure_calculation_mail",
	"fossdoc_shop.setup.ensure_payment_mail",
	"fossdoc_shop.setup.ensure_licence_updated_mail",
	"fossdoc_shop.setup.ensure_late_fee_item",
	"fossdoc_shop.setup.ensure_reminder_mails",
	"fossdoc_shop.setup.add_agreement_paragraph",
	"fossdoc_shop.setup.ensure_portal_menu",
	"fossdoc_shop.rates.refresh",
]

website_route_rules = [{"from_route": "/my-servers", "to_route": "my_servers"}]

doc_events = {
	"Email Queue": {"before_insert": "fossdoc_shop.overrides.set_reply_to"},
	"Customer": {"before_insert": "fossdoc_shop.orders.set_language"},
	"User": {"before_insert": "fossdoc_shop.orders.set_language"},
	"Quotation": {
		"before_insert": "fossdoc_shop.orders.set_language",
		"before_validate": "fossdoc_shop.orders.limit_quantities",
		"validate": "fossdoc_shop.hosting.cart.reset_topup_marker",
	},
	"Sales Order": {
		"before_insert": "fossdoc_shop.orders.set_language",
		"before_validate": [
			"fossdoc_shop.orders.limit_quantities",
			"fossdoc_shop.hosting.cart.check_order",
		],
	},
}

# A payment of a customer is booked as the administrator: see overrides.PaymentRequest.
override_doctype_class = {
	"Payment Request": "fossdoc_shop.overrides.PaymentRequest",
	"Customer": "fossdoc_shop.overrides.Customer",
}

# The Download PDF button of the print page sends the word None and the Pay button of an order is refused to a
# customer: see overrides.download_pdf and overrides.make_payment_request. The contact form is not overridden: frappe_guard
# checks it (the shop checks only its own forms: the calculation and the demo download).
override_whitelisted_methods = {
	"frappe.utils.print_format.download_pdf": "fossdoc_shop.overrides.download_pdf",
	"erpnext.accounts.doctype.payment_request.payment_request.make_payment_request": (
		"fossdoc_shop.overrides.make_payment_request"
	),
}

# The rate of the National Bank: a new one makes the prices in hryvnia (see rates.py).
# The hand-over of the paid servers is looked at every 5 minutes (hosting/handover.py); the payment reminders go out once a day.
scheduler_events = {
	"hourly": ["fossdoc_shop.rates.update"],
	"cron": {
		"*/5 * * * *": ["fossdoc_shop.hosting.handover.retry"],
		"* * * * *": ["fossdoc_shop.hosting.automatic.poll"],
		"0 9 * * *": ["fossdoc_shop.hosting.reminders.enqueue_run"],
	},
}
