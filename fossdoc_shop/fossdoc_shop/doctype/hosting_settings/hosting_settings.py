from frappe.model.document import Document


class HostingSettings(Document):
	"""The switch and the limits of the choice of a server address (off by default; a manager sets them here)."""
