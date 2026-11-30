import frappe
from frappe import _
from frappe.model.document import Document

from fossdoc_shop.hosting import package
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
		for name in ("image_tag", "web_tag"):
			value = (self.get(name) or "").strip()
			if value and not package.valid_tag(value):
				frappe.throw(
					_("Тег образу: рівно 40 символів 0-9 і a-f (повний sha коміту)."), frappe.ValidationError
				)
			self.set(name, value)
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
