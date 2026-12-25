import html

from frappe.model.document import Document


class FossDocShopSettings(Document):
	"""The requisites, the contacts and the colours of the letter and the offer of the shop.

	The deploy of the site fills them (erpnext-infra, press/fossdoc_shop.py); a manager can change them here.
	"""

	def validate(self):
		self.escape_license_key()

	def escape_license_key(self):
		"""The key is XML (<RSAKeyValue>), and Frappe cleans a value with tags as HTML when it saves it: Frappe 15
		escapes the tags it does not know, Frappe 16 removes them, which leaves the numbers without their names: a
		key that signs nothing. The angle brackets are escaped here, before Frappe looks at the value, so the key is
		stored whole on both; `licensing.license_key` unescapes it. A key that was not changed arrives as its mask
		and is left alone."""
		key = self.license_signing_key or ""
		if "<" in key:
			self.license_signing_key = html.escape(html.unescape(key), quote=False)
