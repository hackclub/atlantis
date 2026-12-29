from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache, caches
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from .. import cache_backend
from .base import BaseTestCase

LIMIT = 1000
SMALL = "s" * 100
BIG = "b" * 2000


@patch.object(cache_backend, "MAX_WRITE_BYTES", LIMIT)
class CacheWriteLimitTests(BaseTestCase):
	"""One huge value sent to Postgres can take the database down, so the
	cache leaves it out (Sentry ATLANTIS-BACKEND-Q and -S)."""

	def setUp(self):
		super().setUp()
		cache.clear()
		self.addCleanup(cache.clear)

	def writes(self, run):
		with CaptureQueriesContext(connection) as queries:
			result = run()
		return result, [q["sql"] for q in queries if q["sql"].startswith(("INSERT", "UPDATE"))]

	def test_a_value_over_the_limit_is_never_sent(self):
		for write in (
			lambda: cache.set("k", BIG),
			lambda: cache.add("k", BIG),
			lambda: cache.set_many({"k": BIG}),
		):
			with self.assertLogs(cache_backend.logger, "WARNING"):
				_, sent = self.writes(write)
			self.assertEqual(sent, [])
			self.assertIsNone(cache.get("k"))

	def test_an_older_value_is_dropped_and_not_served(self):
		for write in (lambda: cache.set("k", BIG), lambda: cache.set_many({"k": BIG})):
			cache.set("k", SMALL)
			with self.assertLogs(cache_backend.logger, "WARNING"):
				write()
			self.assertIsNone(cache.get("k"))

	def test_add_leaves_the_value_already_there(self):
		cache.set("k", SMALL)
		with self.assertLogs(cache_backend.logger, "WARNING"):
			self.assertFalse(cache.add("k", BIG))
		self.assertEqual(cache.get("k"), SMALL)

	def test_set_many_keeps_the_rest_and_names_what_it_left_out(self):
		with self.assertLogs(cache_backend.logger, "WARNING"):
			failed = cache.set_many({"a": SMALL, "big": BIG, "b": SMALL})
		self.assertEqual(failed, ["big"])
		self.assertEqual(cache.get_many(["a", "big", "b"]), {"a": SMALL, "b": SMALL})

	def test_set_many_splits_a_batch_over_the_limit(self):
		data = {f"k{n}": f"{n}" * 300 for n in range(6)}
		failed, sent = self.writes(lambda: cache.set_many(data))
		self.assertEqual(failed, [])
		self.assertEqual(len(sent), 3)
		self.assertEqual(cache.get_many(list(data)), data)

	def test_touch_still_works(self):
		cache.set("k", SMALL, 10)
		self.assertTrue(cache.touch("k", 100))
		self.assertEqual(cache.get("k"), SMALL)


class CacheWriteQueryTests(BaseTestCase):
	"""The cache is a database table, so what a write costs is paid by every
	page that makes one."""

	def setUp(self):
		super().setUp()
		cache.clear()
		self.addCleanup(cache.clear)
		# This process has just checked the table's size.
		patcher = patch.object(cache_backend, "_next_cull_check", float("inf"))
		patcher.start()
		self.addCleanup(patcher.stop)

	def _expire(self, key):
		with connection.cursor() as cursor:
			cursor.execute(
				"UPDATE atlantis_cache SET expires = %s WHERE cache_key = %s",
				[timezone.now() - timedelta(minutes=1), cache.make_key(key)],
			)

	def test_a_write_is_one_query(self):
		for write in (
			lambda: cache.set("k", 1),
			lambda: cache.set("k", 2),
			lambda: cache.add("k", 3),
			lambda: cache.add("new", 4),
			lambda: cache.set_many({"a": 5, "b": 6}),
		):
			with CaptureQueriesContext(connection) as queries:
				write()
			sent = [q["sql"] for q in queries if "SAVEPOINT" not in q["sql"]]
			self.assertEqual(len(sent), 1, sent)
		self.assertEqual(
			cache.get_many(["k", "new", "a", "b"]), {"k": 2, "new": 4, "a": 5, "b": 6},
		)

	def test_add_only_takes_a_free_or_expired_key(self):
		self.assertTrue(cache.add("k", "first"))
		self.assertFalse(cache.add("k", "second"))
		self.assertEqual(cache.get("k"), "first")
		self._expire("k")
		self.assertTrue(cache.add("k", "third"))
		self.assertEqual(cache.get("k"), "third")

	def test_a_timeout_is_kept(self):
		cache.set("gone", 1, 0)
		cache.set("kept", 1, None)
		self.assertIsNone(cache.get("gone"))
		self.assertEqual(cache.get("kept"), 1)

	def test_a_full_table_is_still_culled(self):
		with patch.object(caches["default"], "_max_entries", 5):
			for n in range(20):
				cache.set(f"k{n}", n)
			with patch.object(cache_backend, "_next_cull_check", 0.0):
				cache.set("last", 1)
		with connection.cursor() as cursor:
			cursor.execute("SELECT COUNT(*) FROM atlantis_cache")
			self.assertLess(cursor.fetchone()[0], 20)
