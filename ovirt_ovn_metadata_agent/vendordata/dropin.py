"""Drop-in directories: files that packages install (/usr/lib/...) and
that the administrator adds (/etc/...), as systemd does it.

The files of all directories are taken in the order of their names. A file
of a later directory replaces the file of the same name of an earlier one;
an empty file or a link to /dev/null masks it. Hidden files, files without
one of the suffixes and anything but regular files are ignored.

A file writable by its group or by others, larger than
VENDOR_DATA_MAX_BYTES, not UTF-8 or refused by the parser is logged as an
error and skipped: its content runs as root in the VMs. The error is
logged once per version of the file (mtime, size, mode). Directories are
listed on every call and files are read again when they change, so a
package can add a file without a restart of the agent.
"""

import logging
import os
import stat
import threading

from .. import constants as c

LOG = logging.getLogger(__name__)


class DropIns(object):
    def __init__(self, directories, suffixes, parse, what):
        """directories: earliest first (packages, then the administrator);
        None entries are left out. parse(name, text) -> value, raises
        ValueError; what: names the files in the log."""
        self.directories = tuple(d for d in directories if d)
        self.suffixes = tuple(suffixes)
        self._parse = parse
        self._what = what
        self._lock = threading.Lock()
        # path -> (stamp, value or None)
        self._files = {}

    def paths(self):
        """{file name: path} of the files in effect, masked ones too."""
        found = {}
        for directory in self.directories:
            try:
                names = os.listdir(directory)
            except OSError:
                continue
            for name in names:
                if name.startswith('.') or not name.endswith(self.suffixes):
                    continue
                found[name] = os.path.join(directory, name)
        return found

    def entries(self):
        """[(file name, path, value)] in name order; masked and skipped
        files left out."""
        result = []
        for name, path in sorted(self.paths().items()):
            value = self._read(name, path)
            if value is not None:
                result.append((name, path, value))
        return result

    def load(self):
        """[(file name, value)] in name order; masked and skipped files
        left out."""
        return [(name, value) for name, _, value in self.entries()]

    def _read(self, name, path):
        try:
            st = os.stat(path)
        except OSError:
            # Removed meanwhile, or a dangling link.
            return None
        if stat.S_ISCHR(st.st_mode) or (
            stat.S_ISREG(st.st_mode) and st.st_size == 0
        ):
            # /dev/null or empty: masked.
            return None
        if not stat.S_ISREG(st.st_mode):
            return None
        stamp = (st.st_mtime, st.st_size, st.st_mode)
        with self._lock:
            cached = self._files.get(path)
            if cached is not None and cached[0] == stamp:
                return cached[1]
        value = None
        try:
            if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                raise ValueError('writable by group or others')
            if st.st_size > c.VENDOR_DATA_MAX_BYTES:
                raise ValueError(
                    'larger than %d bytes' % c.VENDOR_DATA_MAX_BYTES
                )
            with open(path, 'rb') as f:
                text = f.read(c.VENDOR_DATA_MAX_BYTES + 1).decode('utf-8')
            value = self._parse(name, text)
        except (OSError, ValueError) as e:
            LOG.error('%s %s skipped: %s', self._what, path, e)
            value = None
        with self._lock:
            self._files[path] = (stamp, value)
        return value
