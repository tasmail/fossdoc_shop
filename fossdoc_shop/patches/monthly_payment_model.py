"""M6: one payment pays for one month, and every server has a paid end and a licence end with a buffer.

1. The paid period (`rental_months`) was 2 by default and is 1 now: a value of 2 that was saved is the old default, so it is
   changed to 1; any other value was chosen by the owner and stays (the owner may set 2 again). A setting that was never saved
   gets the new default of the DocType by itself.
2. The servers that exist keep the dates of their licences: `valid_until` stays the end of the licence, and `paid_until` is that
   end less the buffer (the licence of an older server was made for the whole term, which is all that is known), for the server
   and for each of its paid orders (they also get the seats they paid for). A server with a planned order that is not finished gets
   the tail of its chain from the latest one. Idempotent."""

import frappe

from fossdoc_shop.hosting import cart, servers


def execute():
	# the custom fields of the orders are made by `cart.ensure_fields` after the migration; this patch runs before that, so they are
	# made here first (idempotent): the plan of an order is written into them
	cart.ensure_fields()
	rows = frappe.db.sql(
		"SELECT value FROM tabSingles WHERE doctype = 'Hosting Settings' AND field = 'rental_months'"
	)
	if rows and str(rows[0][0]).strip() == "2":
		frappe.db.set_single_value("Hosting Settings", "rental_months", 1)
		frappe.clear_cache(doctype="Hosting Settings")
	servers.backfill()
	servers.seed_tail()  # a planned and unfinished order of a server is the start of its chain
