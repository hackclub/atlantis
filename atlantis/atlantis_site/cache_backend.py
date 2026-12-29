import base64
import logging
import pickle
import time
from datetime import UTC, datetime

from django.conf import settings
from django.core.cache.backends import db
from django.core.cache.backends.base import DEFAULT_TIMEOUT
from django.db import DatabaseError, connections, router, transaction
from django.utils.timezone import now as tz_now

logger = logging.getLogger(__name__)

# The most one statement may send to the cache table, in stored (base64)
# bytes. Postgres holds several copies of a value while it writes the row, so
# one huge value can take the whole database down with it: an Onshape tab's
# mesh did that three times in ten minutes (Sentry ATLANTIS-BACKEND-Q and -S).
MAX_WRITE_BYTES = 32 * 1024 * 1024

# How often each process checks whether the table is over MAX_ENTRIES, in
# seconds. Checking takes a COUNT(*) of the whole table, and running a little
# over the limit until the next check does no harm.
CULL_CHECK_EVERY = 60
_next_cull_check = 0.0


class DatabaseCache(db.DatabaseCache):
	"""Django's database cache, with fewer queries per write on Postgres and a
	limit on how much is written at once.

	Django's own set and add cost three queries each: a COUNT(*) to decide
	whether to cull, a SELECT for the key, and the INSERT or UPDATE. Its
	set_many does all three for every key. Here set and add are one upsert,
	set_many is one for every MAX_WRITE_BYTES of values, and the COUNT(*) runs
	once every CULL_CHECK_EVERY seconds.

	A value over MAX_WRITE_BYTES is not cached. What was cached under its key
	is dropped, so a read misses rather than finding the older value."""

	def _too_big(self, key, pickled):
		# base64 makes 4 characters of every 3 bytes. Worked out rather than
		# measured, so a value that won't be stored is never encoded.
		size = (len(pickled) + 2) // 3 * 4
		if size <= MAX_WRITE_BYTES:
			return False
		logger.warning("Not caching %s: %d bytes is over the limit of %d", key, size, MAX_WRITE_BYTES)
		return True

	def _base_set(self, mode, key, value, timeout=DEFAULT_TIMEOUT):
		# "touch" only changes when a key expires, and passes no value.
		if mode == "touch":
			return super()._base_set(mode, key, value, timeout)
		pickled = pickle.dumps(value, self.pickle_protocol)
		if self._too_big(key, pickled):
			if mode == "set":
				self._base_delete_many([key])
			return False
		alias = router.db_for_write(self.cache_model_class)
		connection = connections[alias]
		if connection.vendor != "postgresql":
			return super()._base_set(mode, key, value, timeout)
		with connection.cursor() as cursor:
			self._cull_if_due(alias, cursor)
			return self._upsert(
				alias, cursor, {key: self._encode(pickled)}, self._expiry(connection, timeout),
				only_expired=mode == "add",
			)

	@staticmethod
	def _encode(pickled):
		return base64.b64encode(pickled).decode("latin1")

	def _expiry(self, connection, timeout):
		"""When something written now with this timeout expires, as the table
		stores it."""
		timeout = self.get_backend_timeout(timeout)
		if timeout is None:
			expires = datetime.max
		else:
			expires = datetime.fromtimestamp(timeout, tz=UTC if settings.USE_TZ else None)
		return connection.ops.adapt_datetimefield_value(expires.replace(microsecond=0))

	def _cull_if_due(self, alias, cursor):
		"""Cull the table if it's over MAX_ENTRIES, checking at most once every
		CULL_CHECK_EVERY seconds in this process."""
		global _next_cull_check
		if time.monotonic() < _next_cull_check:
			return
		_next_cull_check = time.monotonic() + CULL_CHECK_EVERY
		cursor.execute("SELECT COUNT(*) FROM %s" % connections[alias].ops.quote_name(self._table))
		num = cursor.fetchone()[0]
		if num > self._max_entries:
			self._cull(alias, cursor, tz_now().replace(microsecond=0), num)

	def set_many(self, data, timeout=DEFAULT_TIMEOUT, version=None):
		alias = router.db_for_write(self.cache_model_class)
		connection = connections[alias]
		if not data or connection.vendor != "postgresql":
			return super().set_many(data, timeout, version)
		expires = self._expiry(connection, timeout)
		keys = {name: self.make_and_validate_key(name, version=version) for name in data}
		too_big, failed = [], []
		batch, batch_bytes = {}, 0

		def write(batch):
			"""The names that couldn't be stored: all of them or none."""
			stored = self._upsert(
				alias, cursor, {keys[name]: encoded for name, encoded in batch.items()}, expires,
			)
			return [] if stored else list(batch)

		with connection.cursor() as cursor:
			self._cull_if_due(alias, cursor)
			for name, value in data.items():
				pickled = pickle.dumps(value, self.pickle_protocol)
				if self._too_big(keys[name], pickled):
					too_big.append(name)
					continue
				encoded = self._encode(pickled)
				if batch and batch_bytes + len(encoded) > MAX_WRITE_BYTES:
					failed += write(batch)
					batch, batch_bytes = {}, 0
				batch[name] = encoded
				batch_bytes += len(encoded)
			if batch:
				failed += write(batch)
		if too_big:
			self._base_delete_many([keys[name] for name in too_big])
		return too_big + failed

	def _upsert(self, alias, cursor, encoded, expires, only_expired=False):
		"""Write {key: encoded value} in one statement. Returns whether it
		stored anything: every key goes in or none does.

		`only_expired` is what add needs: a key already there is left alone
		unless it has expired. Postgres decides that while it holds the row,
		so of two adds at the same moment exactly one is told it won."""
		quote_name = connections[alias].ops.quote_name
		table = quote_name(self._table)
		key_column, value_column, expires_column = map(quote_name, ("cache_key", "value", "expires"))
		params = []
		for key, value in encoded.items():
			params += [key, value, expires]
		sql = (
			f"INSERT INTO {table} ({key_column}, {value_column}, {expires_column}) VALUES "
			+ ", ".join(["(%s, %s, %s)"] * len(encoded))
			+ f" ON CONFLICT ({key_column}) DO UPDATE SET {value_column} = EXCLUDED.{value_column},"
			f" {expires_column} = EXCLUDED.{expires_column}"
		)
		if only_expired:
			sql += f" WHERE {table}.{expires_column} < %s"
			params.append(connections[alias].ops.adapt_datetimefield_value(tz_now().replace(microsecond=0)))
		try:
			with transaction.atomic(using=alias):
				cursor.execute(sql, params)
				return cursor.rowcount > 0
		except DatabaseError:
			# As Django's set does, give up quietly: a cache write isn't worth
			# failing the request for.
			return False
