"""haproxy processes of the metadata networks, and what they share with
those of the service proxies (service.py).

One haproxy per network runs in the network's netns, listens on
169.254.169.254:80 and forwards to the agent's unix socket, replacing the
X-oVirt-* headers with its own (network id, source IP, network key).

The config comes from a Jinja2 template: templates/haproxy.cfg.j2 of the
package (it follows neutron/common/metadata.py) or the file named by
[HAPROXY] template. The template is read on every start of a haproxy, and
the rendered config must keep the header lines that stop clients from
forging their identity (check_config).

The config file holds the key and is written before the process starts; it
is rewritten only when the process is restarted, so a key always belongs to
one process. After an agent restart running processes are adopted: the key
is read back from their config.
"""

import errno
import logging
import os
import re
import signal
import time

import jinja2

from .. import constants as c
from .. import utils
from ..network import netlink
from ..network import netns
from . import keys

LOG = logging.getLogger(__name__)

HEADERS = c.HEADERS
DEFAULT_TEMPLATE = c.DEFAULT_HAPROXY_TEMPLATE


class TemplateError(Exception):
    """The haproxy template can not be read or rendered, or its output
    lacks a required line."""


def _line(*words):
    return re.compile(
        r'^[ \t]*' + r'[ \t]+'.join(re.escape(w) for w in words) + r'[ \t]*$',
        re.MULTILINE,
    )


def check_config(text, network_id, key):
    """Raise TemplateError unless the config removes the client's X-oVirt-*
    headers from requests and responses and then sets the agent's."""
    request_dels = [_line('http-request', 'del-header', h) for h in HEADERS]
    response_dels = [_line('http-response', 'del-header', h) for h in HEADERS]
    sets = [
        _line('http-request', 'set-header', HEADERS[0], network_id),
        _line('http-request', 'set-header', HEADERS[1], '%[src]'),
        _line('http-request', 'set-header', HEADERS[2], key),
    ]
    positions = {}
    for pattern in request_dels + response_dels + sets:
        match = pattern.search(text)
        if match is None:
            shown = pattern.pattern.replace(re.escape(key), '<key>')
            raise TemplateError(
                'haproxy config of network %s lacks a required line (%s)'
                % (network_id, shown)
            )
        positions[pattern] = match.start()
    if max(positions[p] for p in request_dels) > min(
        positions[p] for p in sets
    ):
        raise TemplateError(
            'haproxy config of network %s sets X-oVirt-* headers before '
            'removing the client ones' % network_id
        )


def load_template(path=None):
    """The template text of path, or of the package's default."""
    path = path or DEFAULT_TEMPLATE
    try:
        with open(path) as f:
            return f.read()
    except (IOError, OSError) as e:
        raise TemplateError(
            'Can not read haproxy template %s: %s' % (path, e.strerror)
        )


def render_template(template, **variables):
    """The haproxy config from template (its text); raises
    TemplateError."""
    env = jinja2.Environment(
        undefined=jinja2.StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
        autoescape=False,
    )
    try:
        return env.from_string(template).render(**variables)
    except jinja2.TemplateError as e:
        raise TemplateError('Invalid haproxy template: %s' % e)


def render(
    network_id,
    key,
    socket,
    pidfile,
    user,
    group,
    rate_limit=None,
    template=None,
):
    """The haproxy config of a network from template (its text; the
    default one if None). rate_limit is None or a dict with base_window,
    base_limit, burst_window, burst_limit."""
    if template is None:
        template = load_template()
    text = render_template(
        template,
        metadata_ip=c.METADATA_IP,
        metadata_port=c.METADATA_PORT,
        network_id=network_id,
        key=key,
        socket=socket,
        pidfile=pidfile,
        user=user,
        group=group,
        rate_limit=rate_limit,
    )
    check_config(text, network_id, key)
    return text


def _read(path):
    try:
        with open(path) as f:
            return f.read()
    except (IOError, OSError):
        return None


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except OSError as e:
        return e.errno == errno.EPERM
    return True


class Processes(object):
    """The haproxy processes of one kind, at most one per network:
    <file_prefix><network id>.conf and .pid in the state directory."""

    file_prefix = ''

    def __init__(self, cfg, nl=None):
        self.cfg = cfg
        self.state_dir = cfg.default.state_dir
        self._nl = nl

    @property
    def nl(self):
        return self._nl if self._nl is not None else netlink.default()

    def _path(self, network_id, suffix):
        return os.path.join(
            self.state_dir, self.file_prefix + network_id + suffix
        )

    def conf_path(self, network_id):
        return self._path(network_id, c.HAPROXY_CONF_SUFFIX)

    def pid_path(self, network_id):
        return self._path(network_id, c.HAPROXY_PID_SUFFIX)

    def read_config(self, network_id):
        """The text of the config file, None if there is none."""
        return _read(self.conf_path(network_id))

    def write_config(self, network_id, text):
        utils.atomic_write(
            self.conf_path(network_id),
            text,
            c.HAPROXY_CONF_MODE,
            group=self.cfg.haproxy.group,
        )

    def start(self, port):
        """Start haproxy for the network of port (sb.MetadataPort or
        sb.ServicePort); a running one is stopped first."""
        raise NotImplementedError

    def is_current(self, port):
        """False if the running haproxy of the network does not fit port
        or the agent and has to be restarted."""
        raise NotImplementedError

    def stop(self, network_id):
        """SIGTERM, after [HAPROXY] stop-timeout s SIGKILL; remove conf and
        pid."""
        pid = self.pid(network_id)
        if pid is not None:
            LOG.info('Stopping haproxy %s of network %s', pid, network_id)
            self._kill(pid, self.cfg.haproxy.stop_timeout)
        utils.remove_file(self.conf_path(network_id))
        utils.remove_file(self.pid_path(network_id))

    @staticmethod
    def _kill(pid, timeout):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError as e:
            if e.errno == errno.ESRCH:
                return
            raise
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not _pid_alive(pid):
                return
            time.sleep(0.1)
        LOG.warning('haproxy %s did not stop, killing it', pid)
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError as e:
            if e.errno != errno.ESRCH:
                raise

    def pid_from_file(self, network_id):
        """The pid in the pid file, whatever process it is."""
        text = _read(self.pid_path(network_id))
        if not text:
            return None
        try:
            return int(text.split()[0])
        except (ValueError, IndexError):
            return None

    def pid(self, network_id):
        """The pid of our haproxy of the network, None if it is not
        running."""
        pid = self.pid_from_file(network_id)
        if pid is None:
            return None
        cmdline = _read('/proc/%d/cmdline' % pid)
        if not cmdline:
            return None
        args = cmdline.split('\0')
        if not any('haproxy' in os.path.basename(a) for a in args[:1]):
            return None
        # The same file under another spelling of the state directory, as
        # /var/run (a symlink to /run) of haproxy started by an older agent.
        conf = os.path.realpath(self.conf_path(network_id))
        if not any(
            os.path.isabs(a) and os.path.realpath(a) == conf for a in args[1:]
        ):
            return None
        return pid

    def is_running(self, network_id):
        """The pid file names a live haproxy with our config: its
        /proc/<pid>/cmdline has 'haproxy' and the config path."""
        return self.pid(network_id) is not None

    def adopt(self, network_id):
        """Take over a running haproxy after an agent restart. False if it
        is not running."""
        if not self.is_running(network_id):
            return False
        LOG.info('Adopted haproxy of network %s', network_id)
        return True

    def running_networks(self):
        """Network ids having a pid file in the state dir (the process may
        be dead)."""
        try:
            names = os.listdir(self.state_dir)
        except OSError:
            return []
        result = []
        for name in names:
            if name.startswith(self.file_prefix) and name.endswith(
                c.HAPROXY_PID_SUFFIX
            ):
                network_id = name[
                    len(self.file_prefix) : -len(c.HAPROXY_PID_SUFFIX)
                ]
                if utils.is_network_id(network_id):
                    result.append(network_id)
        return sorted(result)


class HaproxyManager(Processes):
    """The haproxy processes of the metadata networks."""

    def __init__(self, cfg, keystore, nl=None):
        super().__init__(cfg, nl)
        self.keystore = keystore

    @property
    def socket_path(self):
        return os.path.join(self.state_dir, c.METADATA_SOCKET)

    def _rate_limit(self):
        hcfg = self.cfg.haproxy
        if not hcfg.rate_limit:
            return None
        return {
            'base_window': hcfg.base_window_duration,
            'base_limit': hcfg.base_query_rate_limit,
            'burst_window': hcfg.burst_window_duration,
            'burst_limit': hcfg.burst_query_rate_limit,
        }

    def render(self, network_id, key):
        return render(
            network_id,
            key,
            socket=self.socket_path,
            pidfile=self.pid_path(network_id),
            user=self.cfg.haproxy.user,
            group=self.cfg.haproxy.group,
            rate_limit=self._rate_limit(),
            template=load_template(self.cfg.haproxy.template),
        )

    def start(self, port):
        """Write a config with a new key, check it and start haproxy in the
        network's netns. A stale process of the network is stopped first."""
        network_id = port.network_id
        if self.pid(network_id) is not None:
            self.stop(network_id)
        key = keys.new_key()
        conf = self.conf_path(network_id)
        self.write_config(network_id, self.render(network_id, key))
        binary = self.cfg.haproxy.binary
        utils.run([binary, '-c', '-q', '-f', conf])
        LOG.info('Starting haproxy for network %s', network_id)
        self.keystore.set(network_id, key)
        try:
            returncode, stderr = self.nl.spawn(
                netns.METADATA.ns_name(network_id),
                [binary, '-f', conf],
                timeout=self.cfg.default.command_timeout,
            )
            if returncode != 0:
                raise utils.CommandError(
                    [binary, '-f', conf], returncode, stderr
                )
        except Exception:
            self.keystore.remove(network_id)
            raise

    def is_current(self, port):
        """The key of the running haproxy is known."""
        return self.keystore.has(port.network_id)

    def stop(self, network_id):
        super().stop(network_id)
        self.keystore.remove(network_id)

    def adopt(self, network_id):
        """Take over a running haproxy: load its key into the keystore.
        False if it is not running or its key can not be read."""
        if not self.is_running(network_id):
            return False
        text = self.read_config(network_id)
        key = keys.key_from_config(text) if text else None
        if not key:
            LOG.warning(
                'haproxy of network %s runs, but its key can not be read',
                network_id,
            )
            return False
        self.keystore.set(network_id, key)
        return super().adopt(network_id)
