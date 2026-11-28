import frappe
from frappe import _
from frappe.model.document import Document


class HostingSettings(Document):
	"""The switch and the limits of the choice of a server address (off by default; a manager sets them here)."""

	def validate(self):
		if (self.reservation_minutes or 0) < 1 or (self.max_reservations_per_account or 0) < 1:
			frappe.throw(_("Час резервування та ліміт адрес на акаунт мають бути не менше 1."))
