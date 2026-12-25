"""Per-network secrets that haproxy sends in X-oVirt-Metadata-Key.

A key is created with its haproxy process and lives in its config file;
after an agent restart it is read back from there, so running processes
keep working.
"""

import hmac
import re
import secrets
import threading

from .. import constants

KEY_HEADER = constants.HEADER_KEY

_KEY_LINE = re.compile(
    r'^\s*http-request\s+set-header\s+'
    + re.escape(KEY_HEADER)
    + r'\s+(\S+)\s*$',
    re.MULTILINE | re.IGNORECASE,
)


def new_key():
    return secrets.token_urlsafe(constants.KEY_BYTES)


def key_from_config(text):
    """The key from the 'set-header X-oVirt-Metadata-Key <key>' line of a
    haproxy config, None if there is no such line."""
    match = _KEY_LINE.search(text)
    return match.group(1) if match else None


class KeyStore(object):
    """Thread-safe network_id -> key mapping."""

    def __init__(self):
        self._keys = {}
        self._lock = threading.Lock()

    def set(self, network_id, key):
        with self._lock:
            self._keys[network_id] = key

    def remove(self, network_id):
        with self._lock:
            self._keys.pop(network_id, None)

    def has(self, network_id):
        with self._lock:
            return network_id in self._keys

    def networks(self):
        with self._lock:
            return set(self._keys)

    def check(self, network_id, key):
        """True if key is the key of a known network_id."""
        with self._lock:
            expected = self._keys.get(network_id)
        if expected is None or key is None:
            return False
        return hmac.compare_digest(
            expected.encode('utf-8'), key.encode('utf-8')
        )
