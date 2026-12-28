"""Where the Onshape preview keeps its meshes: the R2 bucket, under onshape/.

They were in the database cache, next to everything else the site needs, until
one tab's mesh was big enough to take Postgres down as it was written (Sentry
ATLANTIS-BACKEND-Q and -S). Small things (tab lists, feature lists, remembered
failures) are still in the cache.

A key names one version of a tab, so what is stored under it never changes.
Nothing here deletes anything: a lifecycle rule on the bucket should expire
onshape/ (60 days, as the cache did). Losing an object only costs reading it
from Onshape again, and so does R2 failing: a read that fails is a miss, and a
write that fails is logged and dropped.

Kept as zlib-compressed JSON, not pickled as the cache does it, so reading an
object can never run code. serve_media doesn't serve this prefix.
"""

import json
import logging
import zlib
from concurrent.futures import ThreadPoolExecutor

from boto3.exceptions import Boto3Error
from botocore.exceptions import BotoCoreError, ClientError
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage

logger = logging.getLogger(__name__)

PREFIX = "onshape"

# The storage opens a connection per thread, so these threads are kept rather
# than started for each request.
_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="atlantis-mesh")

_ERRORS = (OSError, Boto3Error, BotoCoreError, ClientError, zlib.error, ValueError)


def _name(key):
	return f"{PREFIX}/{key.removeprefix('onshape:').replace(':', '/')}"


def get(key):
	"""What is stored under `key`, or None."""
	try:
		with default_storage.open(_name(key)) as file:
			return json.loads(zlib.decompress(file.read()))
	except FileNotFoundError:
		return None
	except _ERRORS:
		logger.warning("Couldn't read %s from storage", key, exc_info=True)
		return None


def set(key, value):
	# Level 1: most of the saving for a fraction of the time, and a reviewer
	# is waiting.
	try:
		packed = zlib.compress(json.dumps(value, separators=(",", ":")).encode(), 1)
		default_storage.save(_name(key), ContentFile(packed))
	except _ERRORS:
		logger.warning("Couldn't write %s to storage", key, exc_info=True)


def get_many(keys):
	"""{key: value} for the keys that are stored, read side by side."""
	keys = list(keys)
	if len(keys) < 2:
		values = map(get, keys)
	else:
		values = _pool.map(get, keys)
	return {key: value for key, value in zip(keys, values) if value is not None}


def set_many(data):
	if len(data) < 2:
		for key, value in data.items():
			set(key, value)
	else:
		list(_pool.map(set, data.keys(), data.values()))
