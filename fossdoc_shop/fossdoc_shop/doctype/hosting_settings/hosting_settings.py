import re

import frappe
from frappe import _
from frappe.model.document import Document

from fossdoc_shop.hosting import automatic, namecheck
from fossdoc_shop.hosting.store import (
	DEFAULT_ATTENTION_HOURS,
	DEFAULT_HANDOVER_ATTEMPTS,
	DEFAULT_RENTAL_MONTHS,
	MAX_RENTAL_MONTHS,
)


class HostingSettings(Document):
	"""The switch, the limits of the server address and the term of a rental (off by default; set by a manager)."""

	def validate(self):
		if (self.reservation_minutes or 0) < 1 or (self.max_reservations_per_account or 0) < 1:
			frappe.throw(_("Час резервування та ліміт адрес на акаунт мають бути не менше 1."))
		if not self.rental_months:
			self.rental_months = DEFAULT_RENTAL_MONTHS  # an empty value is the default, not an error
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
		for name, pattern in (
			("host_repository", r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"),
			("host_workflow", r"[A-Za-z0-9][A-Za-z0-9_.-]*\.ya?ml"),
		):
			value = (self.get(name) or "").strip()
			self.set(name, value)
			if value and not re.fullmatch(pattern, value):
				frappe.throw(
					_("Неправильне значення поля «{0}».").format(self.meta.get_label(name)),
					frappe.ValidationError,
				)
		key = (self.order_public_key or "").strip()
		self.order_public_key = key
		if key and not automatic.valid_public_key(key):
			frappe.throw(_("Публічний ключ замовлення має бути у форматі age1..."), frappe.ValidationError)
		mail = (self.failure_mail or "").strip()
		self.failure_mail = mail
		if mail and not re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+", mail):
			frappe.throw(_("Неправильна адреса для повідомлень про збої."), frappe.ValidationError)
