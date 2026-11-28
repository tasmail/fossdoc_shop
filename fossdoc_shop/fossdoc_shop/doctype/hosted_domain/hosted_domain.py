from frappe.model.document import Document


class HostedDomain(Document):
	"""One row per tenant name: a reservation of the checkout, an ordered name, a tombstone or a blocked name.

	The name of the record is the subdomain, so the database key makes a name unique and decides a race of two
	claims (see hosting/reservation.py). `track_changes` is off: the administrator e-mail must not reach Version.
	"""
