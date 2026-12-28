from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext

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
