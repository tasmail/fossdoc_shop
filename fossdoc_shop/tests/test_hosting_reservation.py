"""The reservation of a tenant name against a fake store (no Frappe site): the lifecycle, the limit and the races."""

import threading
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta

from fossdoc_shop.hosting import reservation as r

NOW = datetime(2026, 11, 28, 12, 0, 0)


class FakeStore(r.Store):
	"""Rows in a dict with the guarantees of the database: a unique name, a lock of the account for the whole
	transaction and a lock of a row that is read for update until the transaction ends."""

	def __init__(self):
		self.rows = {}
		self._db = threading.Lock()  # the statements are atomic
		self._accounts = {}
		self._row_locks = {}
		self._held = threading.local()
		self.after_lock_row = None  # a hook: runs between the read of a missing row and the insert

	@contextmanager
	def transaction(self, account):
		lock = self._accounts.setdefault(account, threading.Lock())
		lock.acquire()
		self._held.rows = []
		try:
			yield
		finally:
			for row_lock in self._held.rows:
				row_lock.release()
			lock.release()

	def lock_row(self, name):
		with self._db:
			row_lock = self._row_locks.setdefault(name, threading.Lock())
		if all(row_lock is not held for held in self._held.rows):
			row_lock.acquire()
			self._held.rows.append(row_lock)
		with self._db:
			row = self.rows.get(name)
			row = dict(row) if row else None
		if row is None and self.after_lock_row:
			self.after_lock_row(name)
		return row

	def live_count(self, account, now, exclude):
		with self._db:
			return sum(
				1
				for n, row in self.rows.items()
				if n != exclude
				and row["status"] == r.RESERVED
				and row["account"] == account
				and row["expires_at"] > now
			)

	def insert(self, row):
		with self._db:
			if row["name"] in self.rows:
				raise r.Duplicate(row["name"])
			self.rows[row["name"]] = {"customer": None, "first_order": None, **row}

	def update(self, name, values):
		with self._db:
			self.rows[name].update(values)

	def put(
		self,
		name,
		status=r.RESERVED,
		account="old@example.org",
		expires_at=NOW + timedelta(minutes=5),
		**more,
	):
		self.rows[name] = {
			"name": name,
			"status": status,
			"account": account,
			"expires_at": expires_at,
			"org_name": "Old",
			"admin_email": "old@example.org",
			"customer": None,
			"first_order": None,
			**more,
		}


def go(store, account="a@example.org", name="acme1", now=NOW, **more):
	args = {"org_name": "Acme", "admin_email": account, "minutes": 30, "limit": 2, **more}
	return r.reserve(store, account=account, subdomain=name, now=now, **args)


class TestLifecycle(unittest.TestCase):
	def setUp(self):
		self.store = FakeStore()

	def test_a_new_name_is_reserved_for_the_minutes_of_the_settings(self):
		out = go(self.store)

		self.assertEqual(out, r.Outcome(r.DONE, NOW + timedelta(minutes=30)))
		row = self.store.rows["acme1"]
		self.assertEqual(
			(row["status"], row["account"], row["org_name"], row["admin_email"], row["expires_at"]),
			("reserved", "a@example.org", "Acme", "a@example.org", NOW + timedelta(minutes=30)),
		)
		self.assertEqual(go(FakeStore(), minutes=45).expires_at, NOW + timedelta(minutes=45))

	def test_the_same_account_renews_while_the_cart_is_open_and_the_row_is_the_same(self):
		go(self.store)
		later = NOW + timedelta(minutes=20)

		out = go(self.store, now=later, org_name="Acme Two")

		self.assertEqual(out, r.Outcome(r.DONE, later + timedelta(minutes=30)))
		self.assertEqual(len(self.store.rows), 1)
		self.assertEqual(self.store.rows["acme1"]["org_name"], "Acme Two")

	def test_the_same_request_twice_is_idempotent(self):
		first, second = go(self.store), go(self.store)

		self.assertEqual(first, second)
		self.assertEqual(len(self.store.rows), 1)

	def test_another_account_cannot_take_a_live_reservation(self):
		go(self.store)
		before = dict(self.store.rows["acme1"])

		out = go(self.store, account="b@example.org", now=NOW + timedelta(minutes=29))

		self.assertEqual(out, r.Outcome(r.TAKEN))
		self.assertEqual(self.store.rows["acme1"], before)

	def test_an_expired_reservation_is_taken_over_lazily_by_another_account(self):
		self.store.put("acme1", customer="CUST-1", first_order="SO-1")

		out = go(self.store, account="b@example.org", now=NOW + timedelta(minutes=6))

		self.assertEqual(out.kind, r.DONE)
		row = self.store.rows["acme1"]
		self.assertEqual(
			(row["account"], row["org_name"], row["admin_email"]), ("b@example.org", "Acme", "b@example.org")
		)
		self.assertEqual((row["customer"], row["first_order"]), (None, None))
		self.assertEqual(row["expires_at"], NOW + timedelta(minutes=36))

	def test_a_reservation_that_expires_exactly_now_is_expired(self):
		self.store.put("acme1", expires_at=NOW)

		self.assertEqual(go(self.store, account="b@example.org").kind, r.DONE)

	def test_the_owner_of_an_expired_reservation_gets_it_back_while_nobody_took_it(self):
		self.store.put("acme1", account="a@example.org", expires_at=NOW - timedelta(hours=3))

		self.assertEqual(go(self.store).kind, r.DONE)
		self.assertEqual(self.store.rows["acme1"]["account"], "a@example.org")

	def test_an_ordered_a_tombstone_and_a_blocked_name_are_never_offered(self):
		for status in (r.ORDERED, r.TOMBSTONE, r.BLOCKED):
			for who in ("old@example.org", "b@example.org"):
				store = FakeStore()
				store.put(
					"acme1", status=status, account="old@example.org", expires_at=NOW - timedelta(days=400)
				)
				before = dict(store.rows["acme1"])

				self.assertEqual(go(store, account=who), r.Outcome(r.TAKEN), (status, who))
				self.assertEqual(store.rows["acme1"], before)

	def test_the_statuses_are_those_of_the_plan(self):
		self.assertEqual(r.STATUSES, ("reserved", "ordered", "tombstone", "blocked"))


class TestLimit(unittest.TestCase):
	def setUp(self):
		self.store = FakeStore()

	def test_two_live_reservations_per_account_and_the_third_is_refused(self):
		self.assertEqual(go(self.store, name="aaaaa").kind, r.DONE)
		self.assertEqual(go(self.store, name="bbbbb").kind, r.DONE)

		self.assertEqual(go(self.store, name="ccccc"), r.Outcome(r.LIMIT))
		self.assertNotIn("ccccc", self.store.rows)

	def test_renewing_a_held_name_is_not_a_new_reservation(self):
		go(self.store, name="aaaaa")
		go(self.store, name="bbbbb")

		self.assertEqual(go(self.store, name="aaaaa").kind, r.DONE)

	def test_an_expired_reservation_does_not_count(self):
		go(self.store, name="aaaaa")
		go(self.store, name="bbbbb")

		self.assertEqual(go(self.store, name="ccccc", now=NOW + timedelta(minutes=31)).kind, r.DONE)

	def test_ordered_and_other_accounts_rows_do_not_count(self):
		self.store.put("ordrd", status=r.ORDERED, account="a@example.org", expires_at=NOW + timedelta(days=1))
		go(self.store, account="b@example.org", name="bbbbb")
		go(self.store, account="b@example.org", name="ccccc")

		self.assertEqual(go(self.store, name="aaaaa").kind, r.DONE)
		self.assertEqual(go(self.store, name="ddddd").kind, r.DONE)

	def test_the_limit_is_a_setting(self):
		self.assertEqual(go(self.store, name="aaaaa", limit=1).kind, r.DONE)
		self.assertEqual(go(self.store, name="bbbbb", limit=1).kind, r.LIMIT)
		self.assertEqual(go(self.store, name="bbbbb", limit=3).kind, r.DONE)

	def test_taking_over_an_expired_name_counts_against_the_limit(self):
		go(self.store, name="aaaaa")
		go(self.store, name="bbbbb")
		self.store.put("stale", expires_at=NOW - timedelta(minutes=1))

		self.assertEqual(go(self.store, name="stale"), r.Outcome(r.LIMIT))
		self.assertEqual(self.store.rows["stale"]["account"], "old@example.org")

	def test_a_taken_name_is_reported_as_taken_not_as_the_limit(self):
		go(self.store, name="aaaaa")
		go(self.store, name="bbbbb")
		go(self.store, account="b@example.org", name="ccccc")

		self.assertEqual(go(self.store, name="ccccc"), r.Outcome(r.TAKEN))


class TestExpiredOwnRow(unittest.TestCase):
	def test_an_expired_own_reservation_is_a_new_one_and_the_limit_applies(self):
		store = FakeStore()
		go(store, name="ccccc")
		later = NOW + timedelta(minutes=31)
		go(store, name="aaaaa", now=later)
		go(store, name="bbbbb", now=later)

		self.assertEqual(go(store, name="ccccc", now=later), r.Outcome(r.LIMIT))
		self.assertEqual(store.rows["ccccc"]["expires_at"], NOW + timedelta(minutes=30))  # untouched

	def test_an_expired_own_reservation_comes_back_while_the_account_is_under_the_limit(self):
		store = FakeStore()
		go(store, name="ccccc")
		later = NOW + timedelta(minutes=31)
		go(store, name="aaaaa", now=later)

		self.assertEqual(go(store, name="ccccc", now=later).kind, r.DONE)
		self.assertEqual(store.live_count("a@example.org", later, ""), 2)

	def test_an_account_cannot_hold_more_than_the_limit_by_renewing_old_names(self):
		store = FakeStore()
		for name in ("aaaaa", "bbbbb", "ccccc", "ddddd"):  # each one expired before the next is claimed
			store.put(name, account="a@example.org", expires_at=NOW - timedelta(minutes=1))
		kinds = [go(store, name=n).kind for n in ("aaaaa", "bbbbb", "ccccc", "ddddd")]

		self.assertEqual(kinds, [r.DONE, r.DONE, r.LIMIT, r.LIMIT])
		self.assertEqual(store.live_count("a@example.org", NOW, ""), 2)

	def test_a_live_own_row_is_renewed_at_the_limit(self):
		store = FakeStore()
		go(store, name="aaaaa")
		go(store, name="bbbbb")

		self.assertEqual(go(store, name="aaaaa", now=NOW + timedelta(minutes=10)).kind, r.DONE)


class TestRaces(unittest.TestCase):
	def run_threads(self, targets):
		results, errors = [None] * len(targets), []
		start = threading.Barrier(len(targets))

		def work(i, target):
			try:
				start.wait()
				results[i] = target()
			except Exception as error:  # noqa: BLE001 - a worker that fails must fail the test
				errors.append(error)

		threads = [threading.Thread(target=work, args=(i, t)) for i, t in enumerate(targets)]
		for t in threads:
			t.start()
		for t in threads:
			t.join(timeout=20)
		self.assertEqual(errors, [])
		return results

	def test_two_connections_that_both_saw_a_missing_row_one_inserts_and_the_other_decides_again(self):
		store = FakeStore()

		def rival(name):  # the other request inserts between our read and our insert
			store.after_lock_row = None
			store.insert(
				{
					"name": name,
					"status": r.RESERVED,
					"account": "b@example.org",
					"org_name": "B",
					"admin_email": "b@example.org",
					"expires_at": NOW + timedelta(minutes=30),
				}
			)

		store.after_lock_row = rival
		out = go(store)

		self.assertEqual(out, r.Outcome(r.TAKEN))
		self.assertEqual(store.rows["acme1"]["account"], "b@example.org")

	def test_the_loser_of_the_insert_race_that_is_the_same_account_renews(self):
		store = FakeStore()

		def double_click(name):
			store.after_lock_row = None
			store.insert(
				{
					"name": name,
					"status": r.RESERVED,
					"account": "a@example.org",
					"org_name": "A",
					"admin_email": "a@example.org",
					"expires_at": NOW + timedelta(minutes=1),
				}
			)

		store.after_lock_row = double_click
		out = go(store)

		self.assertEqual(out.kind, r.DONE)
		self.assertEqual(store.rows["acme1"]["expires_at"], NOW + timedelta(minutes=30))

	def test_a_row_that_keeps_failing_to_insert_does_not_loop(self):
		class Stuck(FakeStore):
			def insert(self, row):
				raise r.Duplicate(row["name"])

		self.assertEqual(go(Stuck()), r.Outcome(r.TAKEN))

	def test_many_accounts_claiming_one_new_name_one_wins(self):
		store = FakeStore()

		results = self.run_threads([lambda i=i: go(store, account=f"u{i}@example.org") for i in range(20)])

		self.assertEqual(sum(1 for x in results if x.kind == r.DONE), 1)
		self.assertEqual(sum(1 for x in results if x.kind == r.TAKEN), 19)
		self.assertEqual(len(store.rows), 1)

	def test_many_accounts_taking_over_one_expired_row_one_wins(self):
		store = FakeStore()
		store.put("acme1", expires_at=NOW - timedelta(minutes=1))

		results = self.run_threads([lambda i=i: go(store, account=f"u{i}@example.org") for i in range(20)])

		self.assertEqual(sum(1 for x in results if x.kind == r.DONE), 1)
		winner = next(f"u{i}@example.org" for i, x in enumerate(results) if x.kind == r.DONE)
		self.assertEqual(store.rows["acme1"]["account"], winner)

	def test_one_account_claiming_many_names_at_once_never_holds_more_than_the_limit(self):
		store = FakeStore()

		results = self.run_threads([lambda i=i: go(store, name=f"name{i}") for i in range(12)])

		self.assertEqual(sum(1 for x in results if x.kind == r.DONE), 2)
		self.assertEqual(sum(1 for x in results if x.kind == r.LIMIT), 10)
		self.assertEqual(store.live_count("a@example.org", NOW, ""), 2)

	def test_the_same_account_pressing_twice_at_once_holds_one_row(self):
		store = FakeStore()

		results = self.run_threads([lambda: go(store) for _ in range(8)])

		self.assertTrue(all(x.kind == r.DONE for x in results))
		self.assertEqual(len(store.rows), 1)
