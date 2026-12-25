"""Caches in front of the engine.

cloud-init makes dozens of requests during a boot; the engine should see one
per VM. TTLCache keeps values for ttl seconds and lets concurrent misses of
one key wait for a single load. PermanentMap holds facts that never change,
such as the VM of a vNIC.
"""

import threading
import time


class TTLCache(object):
    def __init__(self, ttl, clock=time.monotonic):
        self.ttl = ttl
        self.clock = clock
        self._values = {}
        self._key_locks = {}
        self._lock = threading.Lock()

    def _fresh(self, key):
        entry = self._values.get(key)
        if entry is not None and self.clock() - entry[1] < self.ttl:
            return entry
        return None

    def get_or_load(self, key, loader):
        """The cached value of key, or loader() stored for ttl seconds.
        Concurrent callers of a missing key wait for one loader() call;
        its exception propagates to all of them and nothing is stored."""
        with self._lock:
            entry = self._fresh(key)
            if entry is not None:
                return entry[0]
            key_lock = self._key_locks.setdefault(key, threading.Lock())
        with key_lock:
            with self._lock:
                entry = self._fresh(key)
                if entry is not None:
                    return entry[0]
            try:
                value = loader()
                with self._lock:
                    self._values[key] = (value, self.clock())
            finally:
                with self._lock:
                    if self._key_locks.get(key) is key_lock:
                        del self._key_locks[key]
            return value

    def invalidate(self, key):
        with self._lock:
            self._values.pop(key, None)


class PermanentMap(object):
    """A thread-safe dict without expiry."""

    def __init__(self):
        self._values = {}
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            return self._values.get(key)

    def set(self, key, value):
        with self._lock:
            self._values[key] = value

    def discard(self, key):
        with self._lock:
            self._values.pop(key, None)

    def discard_value(self, value):
        """Remove every key mapped to value."""
        with self._lock:
            for key in [k for k, v in self._values.items() if v == value]:
                del self._values[key]

    def __len__(self):
        with self._lock:
            return len(self._values)
