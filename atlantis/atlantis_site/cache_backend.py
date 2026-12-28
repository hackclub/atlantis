import base64
import logging
import pickle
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


class DatabaseCache(db.DatabaseCache):
	"""Django's database cache, with set_many as few statements on Postgres
	and a limit on how much is written at once.

	Django's own set_many calls set once per key, and each set costs three
	queries: a COUNT(*) to decide whether to cull, a SELECT for the key, and
	the INSERT or UPDATE. Here a batch costs one COUNT(*) and one upsert for
	every MAX_WRITE_BYTES of values.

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
		if mode != "touch" and self._too_big(key, pickle.dumps(value, self.pickle_protocol)):
			if mode == "set":
				self._base_delete_many([key])
			return False
		return super()._base_set(mode, key, value, timeout)

	def set_many(self, data, timeout=DEFAULT_TIMEOUT, version=None):
		alias = router.db_for_write(self.cache_model_class)
		connection = connections[alias]
		if not data or connection.vendor != "postgresql":
			return super().set_many(data, timeout, version)
		timeout = self.get_backend_timeout(timeout)
		if timeout is None:
			expires = datetime.max
		else:
			expires = datetime.fromtimestamp(timeout, tz=UTC if settings.USE_TZ else None)
		expires = connection.ops.adapt_datetimefield_value(expires.replace(microsecond=0))
		keys = {name: self.make_and_validate_key(name, version=version) for name in data}
		too_big, failed = [], []
		batch, batch_bytes = {}, 0
		with connection.cursor() as cursor:
			cursor.execute("SELECT COUNT(*) FROM %s" % connection.ops.quote_name(self._table))
			num = cursor.fetchone()[0]
			if num > self._max_entries:
				self._cull(alias, cursor, tz_now().replace(microsecond=0), num)
			for name, value in data.items():
				pickled = pickle.dumps(value, self.pickle_protocol)
				if self._too_big(keys[name], pickled):
					too_big.append(name)
					continue
				encoded = base64.b64encode(pickled).decode("latin1")
				if batch and batch_bytes + len(encoded) > MAX_WRITE_BYTES:
					failed += self._upsert(alias, cursor, keys, batch, expires)
					batch, batch_bytes = {}, 0
				batch[name] = encoded
				batch_bytes += len(encoded)
			if batch:
				failed += self._upsert(alias, cursor, keys, batch, expires)
		if too_big:
			self._base_delete_many([keys[name] for name in too_big])
		return too_big + failed

	def _upsert(self, alias, cursor, keys, batch, expires):
		"""Write {name: encoded value} in one statement. Returns the names it
		failed to store: all of them or none."""
		quote_name = connections[alias].ops.quote_name
		table = quote_name(self._table)
		key_column, value_column, expires_column = map(quote_name, ("cache_key", "value", "expires"))
		params = []
		for name, encoded in batch.items():
			params += [keys[name], encoded, expires]
		try:
			with transaction.atomic(using=alias):
				cursor.execute(
					f"INSERT INTO {table} ({key_column}, {value_column}, {expires_column}) VALUES "
					+ ", ".join(["(%s, %s, %s)"] * len(batch))
					+ f" ON CONFLICT ({key_column}) DO UPDATE SET {value_column} = EXCLUDED.{value_column},"
					f" {expires_column} = EXCLUDED.{expires_column}",
					params,
				)
		except DatabaseError:
			# As set does, give up quietly: a cache write isn't worth
			# failing the request for.
			return list(batch)
		return []
