"""Copies of the payload ISO (config drive) the engine attaches to a VM.

The vdsm hook ejects the ISO from the VM and the agent keeps its files in
<state>/payload/<vm_id>/ (0700, tmpfs). They hold the root password in
clear text: nothing of them is logged.
"""

import collections
import json
import logging
import os
import shutil
import tempfile

import pycdlib

from .. import constants as c
from .. import utils
from ..render import cloudinit
from ..render import ignition

LOG = logging.getLogger(__name__)

LATEST = c.ISO_LATEST_DIR
CONTENT = c.ISO_CONTENT_DIR

Payload = collections.namedtuple(
    'Payload', 'meta_data user_data network_data files'
)


def root_password(payload, user_name=None):
    """The root password set by the engine: the password key of a
    cloud-config user_data, or the passwordHash of the user in an Ignition
    one. None if there is none."""
    if payload is None or not payload.user_data:
        return None
    if cloudinit.is_cloud_config(payload.user_data):
        value = cloudinit.top_level_value(payload.user_data, 'password')
        return str(value) if value not in (None, '') else None
    return ignition.password_of(payload.user_data, user_name)


def _safe_name(name):
    if not name or name in ('.', '..') or '/' in name or '\0' in name:
        raise ValueError('invalid file name %r in the ISO' % (name,))
    return name


def extract_iso(iso_path, target, max_bytes=c.PAYLOAD_MAX_BYTES):
    """Copy the files of an ISO 9660 image with Rock Ridge names (vdsm
    builds it with mkisofs -R -J) into the existing directory target, with
    modes 0700/0600."""
    iso = pycdlib.PyCdlib()
    iso.open(iso_path)
    try:
        if not iso.has_rock_ridge():
            raise ValueError('the ISO has no Rock Ridge names')
        total = 0
        for dirpath, _, filenames in iso.walk(rr_path='/'):
            parts = [_safe_name(p) for p in dirpath.split('/') if p]
            local_dir = os.path.join(target, *parts)
            if not os.path.isdir(local_dir):
                os.makedirs(local_dir, 0o700)
            for name in filenames:
                iso_file = '/'.join([''] + parts + [_safe_name(name)])
                local = os.path.join(local_dir, name)
                with open(local, 'wb') as f:
                    iso.get_file_from_iso_fp(f, rr_path=iso_file)
                os.chmod(local, 0o600)
                total += os.path.getsize(local)
                if total > max_bytes:
                    raise ValueError(
                        'the ISO holds more than %d bytes' % max_bytes
                    )
    finally:
        iso.close()


class PayloadStore(object):
    def __init__(self, state_dir, extract=extract_iso):
        self.root = os.path.join(state_dir, c.PAYLOAD_DIR)
        self.extract = extract

    def _dir(self, vm_id):
        if not utils.is_uuid(vm_id):
            raise ValueError('invalid VM id %r' % (vm_id,))
        return os.path.join(self.root, vm_id)

    def capture(self, vm_id, iso_path):
        """Extract the ISO into a new directory and put it in place of the
        previous copy. True on success; on failure the previous copy is
        removed too (it belongs to an older start)."""
        target = self._dir(vm_id)
        utils.ensure_dir(self.root, 0o700)
        tmp = tempfile.mkdtemp(prefix='.%s-' % vm_id, dir=self.root)
        try:
            self.extract(iso_path, tmp)
            if not os.path.isfile(os.path.join(tmp, LATEST, 'meta_data.json')):
                raise ValueError('no %s/meta_data.json in the ISO' % LATEST)
        except Exception as e:  # pylint: disable=broad-except
            LOG.warning(
                'VM %s: can not copy the payload ISO %s: %s',
                vm_id,
                iso_path,
                e,
            )
            shutil.rmtree(tmp, ignore_errors=True)
            self.discard(vm_id)
            return False
        old = None
        if os.path.exists(target):
            old = tempfile.mkdtemp(prefix='.old-%s-' % vm_id, dir=self.root)
            os.rename(target, os.path.join(old, 'payload'))
        os.rename(tmp, target)
        if old is not None:
            shutil.rmtree(old, ignore_errors=True)
        LOG.info('VM %s: payload ISO copied', vm_id)
        return True

    def has(self, vm_id):
        return os.path.isdir(self._dir(vm_id))

    def load(self, vm_id):
        """Payload of the VM or None if there is no (readable) copy."""
        base = self._dir(vm_id)
        latest = os.path.join(base, LATEST)
        try:
            with open(os.path.join(latest, 'meta_data.json')) as f:
                meta_data = json.load(f)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            LOG.warning('VM %s: unreadable payload copy: %s', vm_id, e)
            return None
        user_data = _read_text(os.path.join(latest, 'user_data'))
        network_data = None
        text = _read_text(os.path.join(latest, 'network_data.json'))
        if text:
            try:
                network_data = json.loads(text)
            except ValueError:
                LOG.warning(
                    'VM %s: invalid network_data.json in payload', vm_id
                )
        files = {}
        content = os.path.join(base, CONTENT)
        if os.path.isdir(content):
            for name in sorted(os.listdir(content)):
                path = os.path.join(content, name)
                if os.path.isfile(path):
                    with open(path, 'rb') as f:
                        files['content/' + name] = f.read()
        return Payload(meta_data, user_data or None, network_data, files)

    def discard(self, vm_id):
        path = self._dir(vm_id)
        if os.path.exists(path):
            shutil.rmtree(path, ignore_errors=True)
            LOG.info('VM %s: payload copy removed', vm_id)

    def vm_ids(self):
        try:
            names = os.listdir(self.root)
        except FileNotFoundError:
            return set()
        return set(n for n in names if utils.is_uuid(n))


def _read_text(path):
    try:
        with open(path, 'rb') as f:
            return f.read().decode('utf-8')
    except FileNotFoundError:
        return None
