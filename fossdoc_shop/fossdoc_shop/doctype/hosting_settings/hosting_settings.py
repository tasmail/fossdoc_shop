import re

import frappe
from frappe import _
from frappe.model.document import Document

from fossdoc_shop.hosting import automatic, github, namecheck
from fossdoc_shop.hosting.store import (
	DEFAULT_ATTENTION_HOURS,
	DEFAULT_BUFFER_MONTHS,
	DEFAULT_HANDOVER_ATTEMPTS,
	DEFAULT_RENTAL_MONTHS,
	MAX_BUFFER_MONTHS,
	MAX_RENTAL_MONTHS,
)


class HostingSettings(Document):
	"""The switch, the limits of the server address and the term of a rental (off by default; set by a manager)."""

	def validate(self):
		if (self.reservation_minutes or 0) < 1 or (self.max_reservations_per_account or 0) < 1:
			frappe.throw(_("Час резервування та ліміт адрес на акаунт мають бути не менше 1."))
		if not self.rental_months:
			self.rental_months = DEFAULT_RENTAL_MONTHS  # an empty value is the default, not an error
		if self.licence_buffer_months is None:
			self.licence_buffer_months = DEFAULT_BUFFER_MONTHS
		if not 0 <= self.licence_buffer_months <= MAX_BUFFER_MONTHS:
			frappe.throw(
				_("Запас ліцензії: від 0 до {0} місяців.").format(MAX_BUFFER_MONTHS), frappe.ValidationError
			)
		if self.rental_months < 1 or self.rental_months > MAX_RENTAL_MONTHS:
			frappe.throw(
				_("Термін оренди сервера: від 1 до {0} місяців.").format(MAX_RENTAL_MONTHS),
				frappe.ValidationError,
			)
		self.check_automatic_values()
		bad = namecheck.invalid_names(self.reserved_names)
		if bad:
			frappe.throw(
				_("Зарезервовані імена: малі літери a-z, цифри та дефіс, по одному в рядку."),
				frappe.ValidationError,
			)
		for name in ("handover_attempts", "attention_hours"):
			if not self.get(name):
				self.set(
					name,
					DEFAULT_HANDOVER_ATTEMPTS if name == "handover_attempts" else DEFAULT_ATTENTION_HOURS,
				)
			if self.get(name) < 1:
				frappe.throw(
					_("Кількість спроб і години очікування мають бути не менше 1."), frappe.ValidationError
				)

	def check_automatic_values(self):
		"""The values of the automatic transport are checked when they are saved, so a typo is found here and not at the
		first paid order."""
		# a field that was never set (None) keeps its default: only a value that is there is trimmed and checked
		for name, valid in (
			("host_repository", github.valid_repository),
			("host_workflow", github.valid_workflow),
			("order_public_key", automatic.valid_public_key),
			("failure_mail", lambda value: bool(re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+", value))),
		):
			if self.get(name) is None:
				continue
			value = self.get(name).strip()
			self.set(name, value)
			if value and not valid(value):
				frappe.throw(
					_("Неправильне значення поля «{0}».").format(_(self.meta.get_label(name))),
					frappe.ValidationError,
				)

	def on_update(self):
		"""The item "Мої сервери" of the portal menu is shown while the hosting is on; the payment letter names the terms while
		the payment reminders are on."""
		from fossdoc_shop import setup

		before = self.get_doc_before_save()
		if before is None or bool(before.enabled) != bool(self.enabled):
			setup.set_portal_menu_enabled(bool(self.enabled))
		if self.payment_reminders_enabled and (before is None or not before.payment_reminders_enabled):
			setup.add_agreement_paragraph()
