import base64
import pickle
from datetime import UTC, datetime

from django.conf import settings
from django.core.cache.backends import db
from django.core.cache.backends.base import DEFAULT_TIMEOUT
from django.db import DatabaseError, connections, router, transaction
from django.utils.timezone import now as tz_now


class DatabaseCache(db.DatabaseCache):
	"""Django's database cache, with set_many as one statement on Postgres.

	Django's own set_many calls set once per key, and each set costs three
	queries: a COUNT(*) to decide whether to cull, a SELECT for the key, and
	the INSERT or UPDATE. Here a batch costs one COUNT(*) and one upsert."""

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
		keys = [self.make_and_validate_key(key, version=version) for key in data]
		params = []
		for key, value in zip(keys, data.values()):
			pickled = base64.b64encode(pickle.dumps(value, self.pickle_protocol)).decode("latin1")
			params += [key, pickled, expires]
		quote_name = connection.ops.quote_name
		table = quote_name(self._table)
		key_column, value_column, expires_column = map(quote_name, ("cache_key", "value", "expires"))
		with connection.cursor() as cursor:
			cursor.execute("SELECT COUNT(*) FROM %s" % table)
			num = cursor.fetchone()[0]
			if num > self._max_entries:
				self._cull(alias, cursor, tz_now().replace(microsecond=0), num)
			try:
				with transaction.atomic(using=alias):
					cursor.execute(
						f"INSERT INTO {table} ({key_column}, {value_column}, {expires_column}) VALUES "
						+ ", ".join(["(%s, %s, %s)"] * len(keys))
						+ f" ON CONFLICT ({key_column}) DO UPDATE SET {value_column} = EXCLUDED.{value_column},"
						f" {expires_column} = EXCLUDED.{expires_column}",
						params,
					)
			except DatabaseError:
				# As set does, give up quietly: a cache write isn't worth
				# failing the request for. set_many returns the keys it failed.
				return list(data)
		return []
