"""EC2 meta-data providers: services of the host that add branches to
latest/meta-data/ for the VMs they know, as AWS serves autoscaling/,
spot/ or events/ ([METADATA] ec2-providers-dir and
package-ec2-providers-dir; README.md).

A provider is a <name>.conf drop-in (vendordata.dropin: name order, /etc
replaces or masks /usr/lib, no restart needed):

    [EC2]
    url=unix:/run/foo/ec2.sock
    paths=autoscaling,spot,events/recommendations
    tags=true
    cache-ttl=5
    negative-cache-ttl=60
    stale-ttl=600
    timeout=2
    ca-file=

paths are the branches the provider may serve; a path may not be or lie
inside a built-in key (ec2.BUILTIN_KEYS) and may not overlap (one a
prefix of the other) a path of a provider earlier in name order: the
later file is skipped. tags=true merges the "tags" of the answer into
tags/instance/ (with [METADATA] ec2-instance-tags).

A provider gets the POST of the vendor data targets
(vendordata.dynamic.request_body) and answers:
- 200 and a JSON object: the branches of the VM ({name: object | string},
  objects are directories, strings leaves served as they are), cached for
  cache-ttl seconds. Keys outside paths, other value types, bad names and
  values deeper than EC2_PROVIDER_MAX_DEPTH are left out with an error
  (logged once per provider file version);
- 404: the provider does not serve the VM; cached for negative-cache-ttl;
- anything else: the last answer if it is at most stale-ttl seconds old,
  else nothing; cached for cache-ttl, logged as a warning.
Answers are cached per (provider, VM), one request at a time per key.
Answers are never logged.
"""

import collections
import configparser
import json
import logging
import os
import re
import ssl
import threading
import time

from .. import config
from .. import constants as c
from ..render import ec2
from ..vendordata import deep_merge
from ..vendordata.dropin import DropIns
from ..vendordata.dynamic import TargetError
from ..vendordata.dynamic import http_post
from ..vendordata.dynamic import redact
from ..vendordata.dynamic import request_body

LOG = logging.getLogger(__name__)

Provider = collections.namedtuple(
    'Provider',
    'name url paths tags cache_ttl negative_ttl stale_ttl timeout ca_file',
)
OPTIONS = (
    'url',
    'paths',
    'tags',
    'cache-ttl',
    'negative-cache-ttl',
    'stale-ttl',
    'timeout',
    'ca-file',
)
DEFAULT_CACHE_TTL = 5
DEFAULT_NEGATIVE_TTL = 60
DEFAULT_STALE_TTL = 600
DEFAULT_TIMEOUT = 2
# Prune expired cache entries when the cache grows past this.
PRUNE_AT = 1024
# At most this many left-out keys are named in the log.
LOG_KEYS = 10

_SEGMENT = re.compile(r'\A%s\Z' % c.EC2_PROVIDER_SEGMENT)
TAGS = 'tags'


def valid_segment(name):
    """A name of a provider path element or answer key."""
    return bool(_SEGMENT.match(name)) and name not in ('.', '..')


def overlaps(a, b):
    """True if one path (tuple of names) is a prefix of the other."""
    n = min(len(a), len(b))
    return a[:n] == b[:n]


def parse_paths(value):
    """paths option "a,b/c" -> (('a',), ('b', 'c')); raises ValueError."""
    paths = []
    for item in value.replace(',', ' ').split():
        path = tuple(item.split('/'))
        if not all(valid_segment(name) for name in path):
            raise ValueError('invalid path %r' % item)
        if path[0] in ec2.BUILTIN_KEYS:
            raise ValueError('path %r is a built-in EC2 key' % item)
        for other in paths:
            if overlaps(path, other):
                raise ValueError(
                    'paths %r and %r overlap' % (item, '/'.join(other))
                )
        paths.append(path)
    if not paths:
        raise ValueError('no paths')
    return tuple(paths)


def parse_provider(file_name, text, default_ca_file=None):
    """A provider file; raises ValueError."""
    name = file_name[: -len(c.EC2_PROVIDER_SUFFIX)]
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(text)
        section = parser[c.EC2_PROVIDER_SECTION]
        unknown = sorted(set(section) - set(OPTIONS))
        if unknown:
            raise ValueError('unknown options: %s' % ', '.join(unknown))
        provider = Provider(
            name=name,
            url=config.target_url(section.get('url', '')),
            paths=parse_paths(section.get('paths', '')),
            tags=section.getboolean('tags', False),
            cache_ttl=section.getfloat('cache-ttl', DEFAULT_CACHE_TTL),
            negative_ttl=section.getfloat(
                'negative-cache-ttl', DEFAULT_NEGATIVE_TTL
            ),
            stale_ttl=section.getfloat('stale-ttl', DEFAULT_STALE_TTL),
            timeout=section.getfloat('timeout', DEFAULT_TIMEOUT),
            ca_file=section.get('ca-file') or default_ca_file,
        )
    except KeyError:
        raise ValueError('no [%s] section' % c.EC2_PROVIDER_SECTION)
    except (configparser.Error, config.ConfigError) as e:
        raise ValueError(str(e))
    if min(provider.cache_ttl, provider.negative_ttl, provider.stale_ttl) < 0:
        raise ValueError('cache times must not be negative')
    if provider.timeout <= 0:
        raise ValueError('timeout must be positive')
    if provider.ca_file and not os.path.isabs(provider.ca_file):
        raise ValueError('ca-file must be an absolute path')
    return provider


def wanted(provider, parts, tags_enabled):
    """True if the provider may change the answer at meta-data/<parts>:
    the meta-data/ listing, its paths and their parent directories, and
    tags/ if it adds instance tags."""
    if not parts:
        return True
    if parts[0] == TAGS:
        return provider.tags and tags_enabled
    path = tuple(parts)
    return any(overlaps(path, own) for own in provider.paths)


class _Entry(object):
    __slots__ = ('value', 'expires', 'good', 'good_at')

    def __init__(self, value, expires, good=None, good_at=None):
        # value: (branches, tags) or None; good: the last 200 answer.
        self.value = value
        self.expires = expires
        self.good = good
        self.good_at = good_at

    def dead(self, now, provider):
        if now < self.expires:
            return False
        return self.good is None or now - self.good_at > provider.stale_ttl


class Ec2Providers(object):
    def __init__(
        self, directories, ca_file=None, post=http_post, clock=time.monotonic
    ):
        """directories: provider file directories, packages first;
        ca_file: the default CA bundle of https providers."""
        self.ca_file = ca_file
        self._files = DropIns(
            directories,
            (c.EC2_PROVIDER_SUFFIX,),
            self._parse,
            'EC2 meta-data provider',
        )
        self._post = post
        self._clock = clock
        self._lock = threading.Lock()
        # (provider, vm_id) -> _Entry
        self._entries = {}
        self._key_locks = {}
        self._prune_at = PRUNE_AT
        self._contexts = {}
        # Errors already logged (per provider file version).
        self._logged = set()

    def _parse(self, file_name, text):
        return parse_provider(file_name, text, self.ca_file)

    def _log_once(self, key, msg, *args):
        with self._lock:
            if key in self._logged:
                return
            self._logged.add(key)
        LOG.error(msg, *args)

    def providers(self):
        """The providers in effect, in name order."""
        accepted = []
        for _, path, provider in self._files.entries():
            clash = None
            for other, other_path in accepted:
                if any(
                    overlaps(a, b) for a in provider.paths for b in other.paths
                ):
                    clash = other_path
                    break
            if clash is not None:
                self._log_once(
                    ('overlap', provider, clash),
                    'EC2 meta-data provider %s skipped: its paths overlap '
                    'those of %s',
                    path,
                    clash,
                )
                continue
            accepted.append((provider, path))
        return [provider for provider, _ in accepted]

    def apply(self, tree, parts, view, tags_enabled):
        """tree (ec2.tree of latest, changed) with the branches and tags of
        the providers that may change the answer at meta-data/<parts>."""
        added_tags = set()
        for provider in self.providers():
            if not wanted(provider, parts, tags_enabled):
                continue
            value = self._get(provider, view)
            if value is None:
                continue
            branches, tags = value
            if branches:
                tree = deep_merge(tree, branches)
            if tags and tags_enabled and provider.tags and TAGS in tree:
                instance = tree[TAGS]['instance']
                for key, tag in tags.items():
                    if key in added_tags:
                        continue
                    if (
                        key.startswith(c.EC2_PROVIDER_TAG_PREFIX)
                        or key not in instance
                    ):
                        instance[key] = tag
                        added_tags.add(key)
        return tree

    def _get(self, provider, view):
        key = (provider, view.vm_id)
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and self._clock() < entry.expires:
                return entry.value
            key_lock = self._key_locks.setdefault(key, threading.Lock())
        with key_lock:
            with self._lock:
                entry = self._entries.get(key)
                if entry is not None and self._clock() < entry.expires:
                    return entry.value
            entry = self._fetch(provider, view, entry)
            with self._lock:
                self._entries[key] = entry
                self._key_locks.pop(key, None)
                self._prune()
            return entry.value

    def _prune(self):
        if len(self._entries) < self._prune_at:
            return
        now = self._clock()
        for key in [
            key
            for key, entry in self._entries.items()
            if entry.dead(now, key[0])
        ]:
            del self._entries[key]
        self._prune_at = max(PRUNE_AT, 2 * len(self._entries))

    def _ssl_context(self, ca_file):
        with self._lock:
            context = self._contexts.get(ca_file)
            if context is None:
                context = ssl.create_default_context(cafile=ca_file)
                self._contexts[ca_file] = context
            return context

    def _fetch(self, provider, view, entry):
        """A new cache entry for the provider and the VM."""
        now = self._clock()
        try:
            context = (
                self._ssl_context(provider.ca_file)
                if provider.url.startswith('https:')
                else None
            )
            body = request_body(view.meta_data, view.vm, view.vm_id)
            data = self._post(
                provider.url,
                json.dumps(body).encode('utf-8'),
                provider.timeout,
                context,
            )
            try:
                answer = json.loads(data.decode('utf-8'))
            except ValueError:
                raise TargetError('answer is not JSON')
            if not isinstance(answer, dict):
                raise TargetError('answer is not a JSON object')
        except (TargetError, ssl.SSLError, OSError) as e:
            if getattr(e, 'status', None) == 404:
                return _Entry(None, now + provider.negative_ttl)
            stale = (
                entry is not None
                and entry.good is not None
                and now - entry.good_at <= provider.stale_ttl
            )
            LOG.warning(
                'VM %s: EC2 meta-data provider %s (%s) failed: %s; %s',
                view.vm_id,
                provider.name,
                redact(provider.url),
                e,
                'serving its last answer' if stale else 'no branches',
            )
            if stale:
                return _Entry(
                    entry.good,
                    now + provider.cache_ttl,
                    entry.good,
                    entry.good_at,
                )
            return _Entry(None, now + provider.cache_ttl)
        value = self._sanitize(provider, answer)
        return _Entry(value, now + provider.cache_ttl, value, now)

    def _sanitize(self, provider, answer):
        """(branches, tags or None) of an answer; what may not be served
        is left out and logged."""
        dropped = []
        branches = {}
        tags = None
        for key, value in answer.items():
            if key == TAGS and provider.tags:
                tags = self._tags(value, dropped)
                continue
            node = self._node(provider, (key,), value, dropped)
            if node is not None:
                branches[key] = node
        if dropped:
            dropped.sort()
            more = len(dropped) - LOG_KEYS
            self._log_once(
                ('dropped', provider),
                'EC2 meta-data provider %s: left out %s%s',
                provider.name,
                ', '.join(dropped[:LOG_KEYS]),
                ' and %d more' % more if more > 0 else '',
            )
        return branches, tags

    @staticmethod
    def _tags(value, dropped):
        if not isinstance(value, dict):
            dropped.append(TAGS)
            return None
        tags = {}
        for key, tag in value.items():
            if isinstance(tag, str) and ec2.instance_tags({key: tag}):
                tags[key] = tag
            else:
                dropped.append('%s/%s' % (TAGS, key))
        return tags

    def _node(self, provider, path, value, dropped):
        """value at path (tuple of names) if the provider may serve it."""
        name = '/'.join(path)
        if not valid_segment(path[-1]) or len(path) > (
            c.EC2_PROVIDER_MAX_DEPTH
        ):
            dropped.append(name)
            return None
        inside = any(path[: len(own)] == own for own in provider.paths)
        parent = any(
            len(own) > len(path) and own[: len(path)] == path
            for own in provider.paths
        )
        if isinstance(value, dict) and (inside or parent):
            result = {}
            for key, item in value.items():
                node = self._node(provider, path + (key,), item, dropped)
                if node is not None:
                    result[key] = node
            return result or None
        if isinstance(value, str) and inside:
            return value
        dropped.append(name)
        return None
