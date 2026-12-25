"""The last start of each VM on this host, as reported by the vdsm hook.

Kept per VM: when it started (wall clock, so the record survives an agent
restart), whether the payload ISO was captured on that start, and a random
id of the boot (instance-id-mode=per-boot). Saved to a JSON file in the
state directory (tmpfs).
"""

import collections
import json
import logging
import threading
import time
import uuid as uuid_mod

from .. import utils

LOG = logging.getLogger(__name__)

VmStart = collections.namedtuple('VmStart', 'started_at payload boot_id macs')


class VmState(object):
    def __init__(self, path=None, clock=time.time):
        self.path = path
        self.clock = clock
        self._lock = threading.Lock()
        self._starts = {}
        self._missing_since = {}
        if path is not None:
            self._starts = self._read()

    def _read(self):
        try:
            with open(self.path) as f:
                raw = json.load(f)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            LOG.warning('Ignoring unreadable %s: %s', self.path, e)
            return {}
        starts = {}
        for vm_id, item in raw.items():
            try:
                starts[vm_id] = VmStart(
                    float(item['started_at']),
                    bool(item['payload']),
                    str(item['boot_id']),
                    tuple(str(m) for m in item.get('macs') or ()),
                )
            except (KeyError, TypeError, ValueError):
                continue
        return starts

    def _save(self):
        if self.path is None:
            return
        data = dict((k, v._asdict()) for k, v in self._starts.items())
        try:
            utils.atomic_write(
                self.path, json.dumps(data, sort_keys=True), 0o600
            )
        except OSError as e:
            LOG.warning('Can not save %s: %s', self.path, e)

    def start(self, vm_id, payload, macs=()):
        record = VmStart(
            self.clock(),
            bool(payload),
            str(uuid_mod.uuid4()),
            tuple(m.lower() for m in macs),
        )
        with self._lock:
            self._starts[vm_id] = record
            self._missing_since.pop(vm_id, None)
            self._save()
        return record

    def gone(self, local_macs, grace):
        """Remove and return the ids of the VMs none of whose MACs has been
        on a port of this chassis for grace seconds (stopped or migrated).
        A VM is given grace seconds from its start to bind its ports."""
        now = self.clock()
        result = []
        with self._lock:
            for vm_id, record in list(self._starts.items()):
                if set(record.macs) & local_macs:
                    self._missing_since.pop(vm_id, None)
                    continue
                since = self._missing_since.setdefault(
                    vm_id, max(now, record.started_at)
                )
                if now - since >= grace:
                    del self._starts[vm_id]
                    self._missing_since.pop(vm_id, None)
                    result.append(vm_id)
            if result:
                self._save()
        return result

    def get(self, vm_id):
        with self._lock:
            return self._starts.get(vm_id)

    def age(self, vm_id):
        """Seconds since the last start of the VM, None if unknown."""
        record = self.get(vm_id)
        if record is None:
            return None
        return self.clock() - record.started_at

    def discard(self, vm_id):
        with self._lock:
            self._missing_since.pop(vm_id, None)
            if self._starts.pop(vm_id, None) is not None:
                self._save()

    def vm_ids(self):
        with self._lock:
            return set(self._starts)
