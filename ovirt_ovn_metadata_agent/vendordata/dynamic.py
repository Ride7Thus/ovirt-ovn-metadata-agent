"""Dynamic vendor data: what services answer about a VM, as Nova's
DynamicJSON.

Targets come from [VENDORDATA] dynamic-targets ("name@url") and from
<name>.conf files of package-targets-dir and targets-dir (see dropin):

    [TARGET]
    url=unix:/run/foo/vendordata.sock
    timeout=5
    ca-file=/etc/pki/foo/ca.pem

url is http(s)://... or unix:/<socket path> (HTTP over the unix socket,
POST /). timeout and ca-file default to dynamic-timeout and
dynamic-ca-file. The names static and cloud-init are reserved; a file
with the name of a dynamic-targets item is skipped (the option wins).

Each target gets a POST of a JSON object with vm-id (the oVirt VM id),
instance-id, hostname, project-id (the data center id), image-id (the
template id) and metadata (the meta of meta_data.json); a JSON object in
the answer becomes
vendor_data2.json[name]. A failed target (connection, TLS, timeout, HTTP
error, an answer that is not a JSON object) is logged as a warning and left
out; the metadata request does not fail. Results are cached per VM for
[ENGINE] cache-ttl seconds. Answers are never logged.
"""

import collections
import configparser
import http.client
import json
import logging
import os
import socket
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request

from .. import config
from .. import constants as c
from ..engine.cache import TTLCache
from .dropin import DropIns

LOG = logging.getLogger(__name__)

Target = collections.namedtuple('Target', 'name url timeout ca_file')
TARGET_OPTIONS = ('url', 'timeout', 'ca-file')


class TargetError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        # The HTTP status of an answer that is not 2xx.
        self.status = status


def redact(url):
    """url without user and password, for the log."""
    if url.startswith(c.VENDOR_TARGET_UNIX):
        return url
    parts = urllib.parse.urlsplit(url)
    netloc = parts.netloc.rpartition('@')[2]
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, '', ''))


def request_body(md, vm, vm_id):
    """The JSON object posted to every target (and EC2 provider). vm-id is
    the oVirt VM id: instance-id is a boot id with
    instance-id-mode=per-boot."""
    return {
        'vm-id': vm_id,
        'instance-id': md.get('uuid'),
        'hostname': md.get('hostname'),
        'project-id': vm.datacenter_id if vm else None,
        'image-id': vm.template_id if vm else None,
        'metadata': dict(md.get('meta') or {}),
    }


HEADERS = {
    'Content-Type': 'application/json',
    'Accept': 'application/json',
}


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__('localhost', timeout=timeout)
        self._path = path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self._path)
        except OSError:
            sock.close()
            raise
        self.sock = sock


def _checked(data):
    if len(data) > c.VENDOR_DATA_MAX_BYTES:
        raise TargetError(
            'answer larger than %d bytes' % c.VENDOR_DATA_MAX_BYTES
        )
    return data


def unix_post(path, body, timeout):
    """POST / over the unix socket path; see http_post."""
    conn = _UnixConnection(path, timeout)
    try:
        conn.request('POST', '/', body=body, headers=HEADERS)
        response = conn.getresponse()
        data = response.read(c.VENDOR_DATA_MAX_BYTES + 1)
        status = response.status
    except (OSError, http.client.HTTPException) as e:
        raise TargetError(str(e) or type(e).__name__)
    finally:
        conn.close()
    if not 200 <= status < 300:
        raise TargetError('HTTP %s' % status, status)
    return _checked(data)


def http_post(url, body, timeout, context):
    """POST body (bytes) as JSON to url (http, https or unix:/socket);
    returns the answer body (bytes). Raises TargetError."""
    if url.startswith(c.VENDOR_TARGET_UNIX):
        return unix_post(url[len(c.VENDOR_TARGET_UNIX) :], body, timeout)
    request = urllib.request.Request(
        url, data=body, method='POST', headers=HEADERS
    )
    try:
        with urllib.request.urlopen(
            request, timeout=timeout, context=context
        ) as response:
            data = response.read(c.VENDOR_DATA_MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        raise TargetError('HTTP %s' % e.code, e.code)
    except (urllib.error.URLError, OSError, ValueError) as e:
        reason = getattr(e, 'reason', e)
        raise TargetError(str(reason) or type(reason).__name__)
    return _checked(data)


class DynamicVendorData(object):
    def __init__(
        self,
        targets,
        timeout=5,
        ca_file=None,
        cache_ttl=30,
        post=http_post,
        directories=(),
    ):
        """targets: ((name, url), ...) of dynamic-targets; directories:
        target file directories, packages first."""
        self.timeout = timeout
        self.ca_file = ca_file
        self._configured = tuple(
            Target(name, url, timeout, ca_file) for name, url in targets
        )
        self._names = frozenset(t.name for t in self._configured)
        self._files = DropIns(
            directories,
            (c.VENDOR_TARGET_SUFFIX,),
            self._parse,
            'vendor data target',
        )
        self._post = post
        self._lock = threading.Lock()
        self._contexts = {}
        self._cache = TTLCache(cache_ttl)

    def _parse(self, file_name, text):
        """A target file; raises ValueError."""
        name = file_name[: -len(c.VENDOR_TARGET_SUFFIX)]
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read_string(text)
            section = parser[c.VENDOR_TARGET_SECTION]
            unknown = sorted(set(section) - set(TARGET_OPTIONS))
            if unknown:
                raise config.ConfigError(
                    'unknown options: %s' % ', '.join(unknown)
                )
            config.target_name(name)
            if name in self._names:
                raise config.ConfigError(
                    'target %r is in [VENDORDATA] dynamic-targets' % (name,)
                )
            url = config.target_url(section.get('url', ''))
            timeout = section.getint('timeout', self.timeout)
            ca_file = section.get('ca-file') or self.ca_file
        except KeyError:
            raise ValueError('no [%s] section' % c.VENDOR_TARGET_SECTION)
        except (configparser.Error, config.ConfigError) as e:
            raise ValueError(str(e))
        if timeout <= 0:
            raise ValueError('timeout must be positive')
        if ca_file and not os.path.isabs(ca_file):
            raise ValueError('ca-file must be an absolute path')
        return Target(name, url, timeout, ca_file)

    def targets(self):
        """The targets in effect: dynamic-targets, then the target files
        in name order."""
        return self._configured + tuple(t for _, t in self._files.load())

    def has_targets(self):
        return bool(self.targets())

    def _ssl_context(self, ca_file):
        with self._lock:
            context = self._contexts.get(ca_file)
            if context is None:
                context = ssl.create_default_context(cafile=ca_file)
                self._contexts[ca_file] = context
            return context

    def load(self, vm_id, md, vm):
        """{name: answer} of the targets that answered, cached per VM (and
        set of targets)."""
        targets = self.targets()
        if not targets:
            return {}
        return self._cache.get_or_load(
            (vm_id, targets), lambda: self._query(vm_id, md, vm, targets)
        )

    def _query(self, vm_id, md, vm, targets):
        body = json.dumps(request_body(md, vm, vm_id)).encode('utf-8')
        result = {}
        for name, url, timeout, ca_file in targets:
            try:
                context = (
                    self._ssl_context(ca_file)
                    if url.startswith('https:')
                    else None
                )
                data = self._post(url, body, timeout, context)
                try:
                    answer = json.loads(data.decode('utf-8'))
                except ValueError:
                    raise TargetError('answer is not JSON')
                if not isinstance(answer, dict):
                    raise TargetError('answer is not a JSON object')
            except (TargetError, ssl.SSLError, OSError) as e:
                LOG.warning(
                    'VM %s: vendor data target %s (%s) left out: %s',
                    vm_id,
                    name,
                    redact(url),
                    e,
                )
                continue
            result[name] = answer
        return result
