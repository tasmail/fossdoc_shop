import frappe
from frappe import _
from frappe.model.document import Document


class HostingSettings(Document):
	"""The switch, the limits of the server address and the term of a rental (off by default; set by a manager)."""

	def validate(self):
		if (self.reservation_minutes or 0) < 1 or (self.max_reservations_per_account or 0) < 1:
			frappe.throw(_("Час резервування та ліміт адрес на акаунт мають бути не менше 1."))
		if (self.rental_months or 0) < 1:
			frappe.throw(_("Термін оренди сервера має бути не менше 1 місяця."))
