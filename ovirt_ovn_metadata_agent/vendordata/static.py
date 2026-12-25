"""Static vendor data from JSON files of [VENDORDATA] static-dir and
cloud-init parts of package-static-dir and static-dir.

default.json, then datacenter-<data center>.json, then
cluster-<cluster>.json are merged (vendordata.deep_merge, later files win).
A missing directory or file adds nothing. A file that is not a JSON object
is logged as an error and skipped; the error is logged once per version of
the file. Files are read again when they change (mtime, size).

Parts (*.yaml, *.yml, *.cfg, *.sh, *.part, see dropin) of both directories
are taken in the order of their names, each as a MIME document named after
its file (vendordata.named_part; a MIME part goes as is); with parts,
"cloud-init" is the list of the parts followed by the "cloud-init" of the
JSON files, so the administrator's keys win.
"""

import json
import logging
import os
import threading

from .. import constants as c
from . import cloud_init_parts
from . import deep_merge
from . import named_part
from .dropin import DropIns

LOG = logging.getLogger(__name__)


def _safe_name(name):
    """A data center or cluster name usable in a file name, else None."""
    if not name or '/' in name or name.startswith('.') or '\0' in name:
        return None
    return name


def _part(name, text):
    """A drop-in cloud-init part: the text as is."""
    del name
    if not text.startswith(c.VENDOR_DATA_PART_HEADERS):
        raise ValueError(
            'not a cloud-init part: the first line must be #cloud-config, '
            '#!<interpreter> or another cloud-init header'
        )
    return text


class StaticVendorData(object):
    def __init__(self, directory, package_directory=None):
        self.directory = directory
        self._lock = threading.Lock()
        # path -> ((mtime, size), dict or None)
        self._files = {}
        self._parts = DropIns(
            (package_directory, directory),
            c.VENDOR_DATA_PART_SUFFIXES,
            _part,
            'vendor data part',
        )

    def _path(self, pattern, name):
        name = _safe_name(name)
        if name is None:
            return None
        return os.path.join(self.directory, pattern % name)

    def needs_placement(self):
        """True if some file depends on the data center or the cluster of
        the VM (the VM must be looked up for them)."""
        try:
            names = os.listdir(self.directory)
        except OSError:
            return False
        prefixes = (
            c.VENDOR_DATA_DATACENTER.split('%s')[0],
            c.VENDOR_DATA_CLUSTER.split('%s')[0],
        )
        return any(
            name.startswith(prefixes) and name.endswith('.json')
            for name in names
        )

    def _read(self, path):
        try:
            st = os.stat(path)
        except OSError:
            return None
        stamp = (st.st_mtime, st.st_size)
        with self._lock:
            cached = self._files.get(path)
            if cached is not None and cached[0] == stamp:
                return cached[1]
        data = None
        try:
            if st.st_size > c.VENDOR_DATA_MAX_BYTES:
                raise ValueError(
                    'larger than %d bytes' % c.VENDOR_DATA_MAX_BYTES
                )
            with open(path) as f:
                data = json.load(f)
            if not isinstance(data, dict):
                data = None
                raise ValueError('not a JSON object')
        except (OSError, ValueError) as e:
            LOG.error('vendor data %s skipped: %s', path, e)
        with self._lock:
            self._files[path] = (stamp, data)
        return data

    def load(self, datacenter=None, cluster=None):
        """The merged vendor data ({} if there is none)."""
        result = {}
        paths = (
            os.path.join(self.directory, c.VENDOR_DATA_DEFAULT),
            self._path(c.VENDOR_DATA_DATACENTER, datacenter),
            self._path(c.VENDOR_DATA_CLUSTER, cluster),
        )
        for path in paths:
            if path is None:
                continue
            data = self._read(path)
            if data:
                result = deep_merge(result, data)
        parts = [named_part(name, text) for name, text in self._parts.load()]
        if parts:
            key = c.VENDOR_DATA_CLOUD_INIT_KEY
            result = dict(result)
            result[key] = parts + cloud_init_parts(result.get(key))
        return result
