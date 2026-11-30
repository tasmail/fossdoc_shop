"""M5b: the servers that were made before the page "Мої сервери" get their seats and the end of the licence in their row,
read once from the first order, so the page never parses a licence file. Idempotent."""

from fossdoc_shop.hosting import servers


def execute():
	servers.backfill()
