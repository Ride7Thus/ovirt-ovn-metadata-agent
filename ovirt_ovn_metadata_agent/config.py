"""Agent configuration.

The main file and conf.d/*.conf next to it are INI files read in order
(conf.d sorted by name), later files override earlier ones. Option names use
dashes; on the returned Config they become attributes with underscores, one
object per section: cfg.default.state_dir, cfg.ovn.integration_bridge,
cfg.haproxy.user. Unknown sections and options are logged and ignored, a
value of a wrong type is an error.
"""

import configparser
import glob
import ipaddress
import logging
import os
import re

from . import constants

LOG = logging.getLogger(__name__)

CONF_DIR = constants.CONF_DIR
MAIN_FILE = constants.MAIN_CONF_FILE

PROVISION_MODES = ('local-vms', 'all')
LOG_LEVELS = ('DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL')
INSTANCE_ID_MODES = ('vm-id', 'per-boot')
USER_DATA_MODES = ('always', 'first-boot')
PAYLOAD_MODES = ('merge', 'prefer', 'off')
PASSWORD_EXPOSURES = ('boot-window', 'never', 'always')
CLOUD_INIT_ISO_MODES = ('eject', 'keep')
DMI_FIELDS = constants.DMI_FIELDS
IMDSV2_MODES = ('off', 'optional', 'required')
META_SOURCES = constants.META_SOURCES
TARGET_SCHEMES = constants.VENDOR_TARGET_SCHEMES

_LABEL = r'[a-z0-9_]([a-z0-9_-]*[a-z0-9_])?'
_HOST_NAME = re.compile(r'%s(\.%s)*\Z' % (_LABEL, _LABEL))


class ConfigError(Exception):
    pass


def _str(value):
    return value.strip()


def _optional_str(value):
    value = value.strip()
    return value or None


def _int(value):
    try:
        result = int(value)
    except ValueError:
        raise ConfigError('not an integer: %r' % value)
    if result < 0:
        raise ConfigError('negative value: %r' % value)
    return result


def _float(value):
    try:
        result = float(value)
    except ValueError:
        raise ConfigError('not a number: %r' % value)
    if result < 0:
        raise ConfigError('negative value: %r' % value)
    return result


def _list(value):
    """Items separated by commas or white space."""
    return tuple(item for item in value.replace(',', ' ').split() if item)


def _bool(value):
    lowered = value.strip().lower()
    if lowered in ('1', 'yes', 'true', 'on'):
        return True
    if lowered in ('0', 'no', 'false', 'off'):
        return False
    raise ConfigError('not a boolean: %r' % value)


def _choices(choices):
    """A list (see _list) of items out of choices."""

    def parse(value):
        items = _list(value)
        for item in items:
            if item not in choices:
                raise ConfigError(
                    '%r is not one of %s' % (item, ', '.join(choices))
                )
        return items

    return parse


def target_url(url):
    """url of a dynamic vendor data target: http(s)://... or
    unix:/<socket path>; raises ConfigError."""
    if not url.startswith(TARGET_SCHEMES):
        raise ConfigError(
            '%r is not http(s)://<address> or unix:/<socket>' % (url,)
        )
    return url


def target_name(name):
    """name of a dynamic vendor data target; raises ConfigError."""
    if not name:
        raise ConfigError('empty target name')
    if name in constants.VENDOR_DATA_RESERVED_NAMES:
        raise ConfigError('target name %r is reserved' % (name,))
    return name


def _targets(value):
    """Nova's vendordata_dynamic_targets: "name@url" items separated by
    commas or white space -> ((name, url), ...); url: see target_url."""
    targets = []
    for item in _list(value):
        name, at, url = item.partition('@')
        if not name or not at or not url.startswith(TARGET_SCHEMES):
            raise ConfigError(
                '%r is not "<name>@http(s)://<address>" or '
                '"<name>@unix:/<socket>"' % (item,)
            )
        target_name(name)
        if name in dict(targets):
            raise ConfigError('target name %r is used twice' % (name,))
        targets.append((name, url))
    return tuple(targets)


def _int_range(low, high):
    def parse(value):
        result = _int(value)
        if not low <= result <= high:
            raise ConfigError(
                '%d is not between %d and %d' % (result, low, high)
            )
        return result

    return parse


def _ip_port(value):
    """<IPv4>:<port> or [<IPv6>]:<port> -> (ip, port); empty -> None. No
    names: haproxy would resolve one only at its start and keep the address
    for months."""
    value = value.strip()
    if not value:
        return None
    host, _, port = value.rpartition(':')
    bracketed = host.startswith('[') and host.endswith(']')
    try:
        ip = ipaddress.ip_address(host[1:-1] if bracketed else host)
        port = int(port) if port.isdigit() else 0
    except ValueError:
        ip = None
    if (
        ip is None
        or bracketed != (ip.version == 6)
        or not 1 <= port <= 65535
        or ip.is_unspecified
        or ip.is_multicast
    ):
        raise ConfigError(
            '%r is not <IPv4 address>:<port> or [<IPv6 address>]:<port>'
            % (value,)
        )
    return str(ip), port


def _sni_targets(value):
    """Items "name@address" separated by commas or white space ->
    ((name in lower case, (ip, port)), ...); address: see _ip_port."""
    targets = {}
    for item in _list(value):
        name, _, address = item.partition('@')
        name = name.lower()
        if not address or not _HOST_NAME.match(name) or len(name) > 253:
            raise ConfigError('%r is not <host name>@<address>' % (item,))
        if name in targets:
            raise ConfigError('name %r is used twice' % (name,))
        targets[name] = _ip_port(address)
    return tuple(sorted(targets.items()))


def _choice(choices, upper=False):
    def parse(value):
        value = value.strip()
        if upper:
            value = value.upper()
        if value not in choices:
            raise ConfigError(
                '%r is not one of %s' % (value, ', '.join(choices))
            )
        return value

    return parse


SCHEMA = {
    'DEFAULT': {
        'state-dir': (_str, constants.DEFAULT_STATE_DIR),
        'provision-mode': (_choice(PROVISION_MODES), 'local-vms'),
        'resync-interval': (_int, 60),
        'teardown-grace': (_int, 60),
        'log-level': (_choice(LOG_LEVELS, upper=True), 'INFO'),
        # Reconciler: wait after a SB change before a pass (seconds).
        'sync-debounce': (_float, 1.0),
        # Reconciler: haproxy restarts back off up to this many seconds;
        # the backoff resets once a process lived restart-stable-after s.
        'restart-backoff-max': (_int, 60),
        'restart-stable-after': (_int, 60),
        # Timeout of the haproxy commands (haproxy -c, the start of haproxy).
        'command-timeout': (_int, 30),
    },
    'OVN': {
        'ovn-sb-remote': (_optional_str, None),
        'ovn-sb-private-key': (_str, '/etc/pki/vdsm/ovn/ovn-key.pem'),
        'ovn-sb-certificate': (_str, '/etc/pki/vdsm/ovn/ovn-cert.pem'),
        'ovn-sb-ca-cert': (_str, '/etc/pki/vdsm/ovn/ca-cert.pem'),
        'integration-bridge': (_optional_str, None),
        'ovs-db': (_str, 'unix:/var/run/openvswitch/db.sock'),
        # OVSDB command timeouts (seconds).
        'sb-timeout': (_int, 60),
        'ovs-timeout': (_int, 30),
        # SB connection retries back off up to this many seconds.
        'sb-retry-max': (_int, 60),
    },
    'HAPROXY': {
        'binary': (_str, '/usr/sbin/haproxy'),
        # Jinja2 template of the haproxy config; empty: the package's one.
        'template': (_optional_str, None),
        'user': (_str, 'ovirt-ovn-metadata'),
        'group': (_str, 'ovirt-ovn-metadata'),
        # SIGTERM, then SIGKILL after this many seconds.
        'stop-timeout': (_int, 5),
        'rate-limit': (_bool, False),
        'base-window-duration': (_int, 10),
        'base-query-rate-limit': (_int, 10),
        'burst-window-duration': (_int, 10),
        'burst-query-rate-limit': (_int, 10),
    },
    'SERVICE_PROXY': {
        # Where the service proxy of every network forwards to. Both empty:
        # the service proxy is off. Never taken from OVN.
        'target': (_ip_port, None),
        # "name@address" items: TLS connections with this server name
        # (SNI) go to the address instead of the target.
        'sni-targets': (_sni_targets, ()),
        # Connections of one network, and of one client address in it.
        'max-connections': (_int_range(1, 65535), 1024),
        'max-connections-per-source': (_int_range(1, 65535), 64),
        # TCP keepalive (seconds, seconds, probes).
        'keepalive-idle': (_int_range(1, 32767), 30),
        'keepalive-interval': (_int_range(1, 32767), 10),
        'keepalive-count': (_int_range(1, 127), 3),
    },
    'ENGINE': {
        'url': (_optional_str, None),
        'ca-file': (_str, '/etc/pki/vdsm/certs/cacert.pem'),
        'user': (_str, 'ovirt-ovn-metadata@internal'),
        'password-file': (
            _str,
            os.path.join(constants.CONF_DIR, 'engine.secret'),
        ),
        'timeout': (_int, 10),
        # Repeats of a request after a network error or 5xx; pauses
        # 0.5, 1, 2, ... seconds.
        'retries': (_int, 3),
        'cache-ttl': (_int, 30),
        'mgmt-interface': (_str, 'ovirtmgmt'),
        'datacenter': (_optional_str, None),
    },
    'METADATA': {
        'instance-id-mode': (_choice(INSTANCE_ID_MODES), 'vm-id'),
        'user-data-mode': (_choice(USER_DATA_MODES), 'always'),
        'payload-mode': (_choice(PAYLOAD_MODES), 'merge'),
        'root-password-exposure': (
            _choice(PASSWORD_EXPOSURES),
            'boot-window',
        ),
        'root-password-window': (_int, 600),
        'availability-zone': (_str, 'cluster'),
        'require-port-security': (_bool, False),
        'enable-openstack': (_bool, True),
        'enable-ec2': (_bool, True),
        # OS types (osinfo) whose VMs get Ignition instead of cloud-config,
        # as the engine's vmInitType=ignition_<version>, and the Ignition
        # version added when the custom script has none.
        'ignition-os-types': (_list, ('rhcos_x64',)),
        'ignition-version': (_str, '2.3.0'),
        # IMDSv2 tokens on the EC2 paths: off, optional (checked when
        # sent), required.
        'imdsv2': (_choice(IMDSV2_MODES), 'off'),
        # meta of meta_data.json from the VM: custom-properties, tags,
        # description, comment (JSON objects of strings); in this order,
        # the later source wins.
        'meta-sources': (_choices(META_SOURCES), ()),
        # EC2 meta-data/tags/instance/ from the meta-sources.
        'ec2-instance-tags': (_bool, False),
        # Jinja2 template of the cloud-config user_data rendered from the
        # engine data; empty: the built-in render.
        'user-data-template': (_optional_str, None),
        # <name>.conf EC2 meta-data providers of the administrator and of
        # packages (branches of latest/meta-data/).
        'ec2-providers-dir': (
            _str,
            os.path.join(constants.CONF_DIR, 'ec2-meta.d'),
        ),
        'package-ec2-providers-dir': (
            _str,
            os.path.join(constants.LIB_DIR, 'ec2-meta.d'),
        ),
    },
    'VENDORDATA': {
        # default.json, datacenter-<name>.json, cluster-<name>.json, and
        # cloud-init parts that replace or mask those of packages.
        'static-dir': (
            _str,
            os.path.join(constants.CONF_DIR, 'vendor-data.d'),
        ),
        # cloud-init parts of packages.
        'package-static-dir': (
            _str,
            os.path.join(constants.LIB_DIR, 'vendor-data.d'),
        ),
        # "name@https://address" or "name@unix:/socket" items:
        # vendor_data2.json[name] is what the address answers to a POST
        # with the VM's data.
        'dynamic-targets': (_targets, ()),
        # <name>.conf target files of the administrator and of packages.
        'targets-dir': (
            _str,
            os.path.join(constants.CONF_DIR, 'vendor-targets.d'),
        ),
        'package-targets-dir': (
            _str,
            os.path.join(constants.LIB_DIR, 'vendor-targets.d'),
        ),
        'dynamic-timeout': (_int, 5),
        # CA bundle for https targets; empty: the system CAs.
        'dynamic-ca-file': (_optional_str, None),
    },
    'HOOK': {
        'cloud-init-iso': (_choice(CLOUD_INIT_ISO_MODES), 'eject'),
        'dmi-field': (_choice(DMI_FIELDS), 'asset'),
        'control-socket-group': (_str, 'kvm'),
    },
}

_NO_DEFAULT_SECTION = '__no_default_section__'


class Section(object):
    """Options of one section as attributes."""

    def __init__(self, values):
        for name, value in values.items():
            setattr(self, attr_name(name), value)

    def __getattr__(self, name):
        """Only called for a missing option: a clear error for a typo."""
        raise AttributeError('no configuration option %r' % name)

    def __repr__(self):
        return 'Section(%r)' % (self.__dict__,)


class Config(object):
    """One Section per SCHEMA section, named after it in lower case."""

    def __init__(self, sections):
        self.default = Section(sections['DEFAULT'])
        self.ovn = Section(sections['OVN'])
        self.haproxy = Section(sections['HAPROXY'])
        self.service_proxy = Section(sections['SERVICE_PROXY'])
        self.engine = Section(sections['ENGINE'])
        self.metadata = Section(sections['METADATA'])
        self.vendordata = Section(sections['VENDORDATA'])
        self.hook = Section(sections['HOOK'])

    @property
    def service_proxy_enabled(self):
        scfg = self.service_proxy
        return scfg.target is not None or bool(scfg.sni_targets)


def attr_name(name):
    return name.lower().replace('-', '_')


def default_paths(main=MAIN_FILE):
    """The main file followed by the sorted conf.d/*.conf next to it."""
    conf_d = os.path.join(os.path.dirname(main) or '.', 'conf.d')
    return [main] + sorted(glob.glob(os.path.join(conf_d, '*.conf')))


def load(paths=None):
    """Read main file and conf.d/*.conf (sorted), later files override.
    Returns Config. Unknown options -> warning, not error."""
    if paths is None:
        paths = default_paths()
    parser = configparser.ConfigParser(
        default_section=_NO_DEFAULT_SECTION, interpolation=None
    )
    read = parser.read(paths)
    LOG.debug('Configuration files read: %s', read)

    sections = {}
    for section, options in SCHEMA.items():
        sections[section] = {
            name: default for name, (_, default) in options.items()
        }

    for raw_section in parser.sections():
        section = raw_section.upper()
        options = SCHEMA.get(section)
        if options is None:
            LOG.warning('Unknown configuration section [%s]', raw_section)
            continue
        for name, raw_value in parser.items(raw_section):
            if name not in options:
                LOG.warning(
                    'Unknown configuration option [%s] %s', raw_section, name
                )
                continue
            parse = options[name][0]
            try:
                sections[section][name] = parse(raw_value)
            except ConfigError as e:
                raise ConfigError('[%s] %s: %s' % (raw_section, name, e))
    return Config(sections)
