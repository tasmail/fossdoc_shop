"""The Frappe storage of the reservations: the DocType `Hosted Domain` and the settings `Hosting Settings`."""

import hashlib
from contextlib import contextmanager

import frappe

from fossdoc_shop.hosting import namecheck, reservation

DOCTYPE = "Hosted Domain"
SETTINGS = "Hosting Settings"
LOCK_SECONDS = 10
DEFAULT_RENTAL_MONTHS = 1  # used when the setting is empty or 0: one payment pays for one month
MAX_RENTAL_MONTHS = 36  # the upper bound of the paid period of one payment
DEFAULT_BUFFER_MONTHS = 1  # the licence ends this many months after the paid period
MAX_BUFFER_MONTHS = 12
DEFAULT_HANDOVER_ATTEMPTS = 5
DEFAULT_ATTENTION_HOURS = 24
_COLUMNS = ("status", "expires_at", "account", "org_name", "admin_email", "customer", "first_order")


def _stored(doctype: str, field: str):
	"""The value of a Single field as it was saved: None only when it was NEVER saved (the default applies); a field that
	the owner cleared is "" even when the table holds NULL."""
	rows = frappe.db.sql("SELECT value FROM tabSingles WHERE doctype = %s AND field = %s", (doctype, field))
	return None if not rows else (rows[0][0] or "")


def default_of(field: str) -> str:
	"""The default that the DocType gives a field (the one place that holds it)."""
	return frappe.get_meta(SETTINGS).get_field(field).default or ""


def _stored_or(doctype: str, field: str) -> str:
	"""A setting with a default: never saved is the default of the DocType, saved empty is empty."""
	value = _stored(doctype, field)
	return default_of(field) if value is None else value


def _buffer(value) -> int:
	"""0 is a value (no buffer); only a setting that was never saved is the default."""
	return DEFAULT_BUFFER_MONTHS if value is None else int(value or 0)


def settings() -> dict:
	"""The switch and the limits, with the defaults of the plan for a value that is not set."""
	get = frappe.db.get_single_value
	return {
		"enabled": bool(get(SETTINGS, "enabled")),
		"minutes": int(get(SETTINGS, "reservation_minutes") or reservation.DEFAULT_MINUTES),
		"limit": int(get(SETTINGS, "max_reservations_per_account") or reservation.DEFAULT_LIMIT),
		"rental_months": min(
			max(int(get(SETTINGS, "rental_months") or DEFAULT_RENTAL_MONTHS), 1), MAX_RENTAL_MONTHS
		),
		"licence_buffer_months": min(
			max(int(_buffer(_stored(SETTINGS, "licence_buffer_months"))), 0), MAX_BUFFER_MONTHS
		),
		"reminders": bool(get(SETTINGS, "payment_reminders_enabled")),
		"transport": "automatic" if get(SETTINGS, "automatic_transport") else "manual",
		"host": (get(SETTINGS, "host") or "").strip(),
		"order_public_key": (_stored_or(SETTINGS, "order_public_key")).strip(),
		"host_repository": (_stored_or(SETTINGS, "host_repository")).strip(),
		"host_workflow": (_stored_or(SETTINGS, "host_workflow")).strip(),
		"failure_mail": (_stored_or(SETTINGS, "failure_mail")).strip(),
		"reserved_names": namecheck.parse_names(_stored(SETTINGS, "reserved_names")),
		"max_attempts": max(int(get(SETTINGS, "handover_attempts") or DEFAULT_HANDOVER_ATTEMPTS), 1),
		"attention_hours": max(int(get(SETTINGS, "attention_hours") or DEFAULT_ATTENTION_HOURS), 1),
	}


def lock_key(account: str) -> str:
	return "fds_host:" + hashlib.sha1(f"{frappe.local.site}:{account}".encode()).hexdigest()


class FrappeStore(reservation.Store):
	@contextmanager
	def transaction(self, account: str):
		"""The lock of the account is the lock of the connection (GET_LOCK) as in `payment_state.document_lock`:
		a row lock would not renew the snapshot that the transaction opened. Commit before the release."""
		key = lock_key(account)
		got = frappe.db.sql("SELECT GET_LOCK(%s, %s)", (key, LOCK_SECONDS))[0][0] == 1
		if not got:
			frappe.throw(
				frappe._("Не вдалося зарезервувати адресу зараз. Спробуйте ще раз."), frappe.ValidationError
			)
		try:
			frappe.db.commit()  # nothing is written yet: this only renews the snapshot
			yield
			frappe.db.commit()
		except BaseException:
			frappe.db.rollback()
			raise
		finally:
			frappe.db.sql("SELECT RELEASE_LOCK(%s)", (key,))

	def lock_row(self, name: str) -> dict | None:
		# A locking read of a row that does not exist takes a gap lock, and several requests that hold one and
		# then insert deadlock (found on MariaDB). So a missing row is read without a lock: the unique key decides.
		if not frappe.db.sql("SELECT 1 FROM `tabHosted Domain` WHERE name = %s", (name,)):
			return None
		rows = frappe.db.sql(
			f"SELECT name, {', '.join(f'`{c}`' for c in _COLUMNS)} FROM `tabHosted Domain` WHERE name = %s FOR UPDATE",
			(name,),
			as_dict=True,
		)
		return rows[0] if rows else None

	def live_count(self, account: str, now, exclude: str) -> int:
		return frappe.db.sql(
			"SELECT COUNT(*) FROM `tabHosted Domain` WHERE status = %s AND account = %s AND expires_at > %s"
			" AND name != %s",
			(reservation.RESERVED, account, now, exclude),
		)[0][0]

	def insert(self, row: dict) -> None:
		doc = frappe.get_doc(
			{"doctype": DOCTYPE, "subdomain": row["name"], **{k: v for k, v in row.items() if k != "name"}}
		)
		try:
			doc.insert(ignore_permissions=True)
		except (frappe.DuplicateEntryError, frappe.UniqueValidationError):
			frappe.db.commit()  # nothing is written yet: this only renews the snapshot, so the next read sees the row
			raise reservation.Duplicate(row["name"]) from None

	def update(self, name: str, values: dict) -> None:
		frappe.db.set_value(DOCTYPE, name, values, update_modified=True)


def release(name: str, account: str, now) -> None:
	"""End the reservation of a name that the account holds and that is not ordered: it stops counting to the limit.
	The row stays (a name is never deleted) and, as an expired reservation, is free for any account to claim."""
	if frappe.db.get_value(DOCTYPE, name, ["status", "account"], as_dict=True) == {
		"status": reservation.RESERVED,
		"account": account,
	}:
		frappe.db.set_value(DOCTYPE, name, "expires_at", now, update_modified=True)


def set_dns_check(name: str, unknown: bool) -> None:
	"""Remember that the live DNS check of the name could not be made (`unknown`), or clear the mark."""
	frappe.db.set_value(DOCTYPE, name, "dns_check", "unknown" if unknown else "", update_modified=False)
