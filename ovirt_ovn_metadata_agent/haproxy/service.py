"""haproxy processes of the service proxies.

One haproxy per network with a service proxy port passes TCP connections to
<port IP>:<TCP port of the port> on to [SERVICE_PROXY] target, or to the one
of sni-targets that the client names in its TLS ClientHello. The targets
come from the host's configuration only: whoever can write to OVN must not
be able to point the proxy at another address of the management network.

haproxy runs in the host's network namespace, to reach the target, and
inherits a listening socket that the agent opened in the network's
ovnsvc-* namespace. So the VMs reach nothing but that one TCP port.

The connections live for days. A running haproxy is therefore kept over
restarts and upgrades of the agent, and is restarted only when the settings
it was started with (the "# settings:" line of its config) no longer match
the port or the configuration, whatever else changed in the template.
"""

import ipaddress
import json
import logging
import re

from .. import constants as c
from .. import utils
from ..network import netns
from . import manager

LOG = logging.getLogger(__name__)

_SETTINGS_LINE = re.compile(r'^# settings: (\{.*\})$', re.MULTILINE)
_VERSION = re.compile(r'version (\d+)\.(\d+)')


def format_target(target):
    """(ip, port) as haproxy and people write it."""
    ip, port = target
    if ipaddress.ip_address(ip).version == 6:
        ip = '[%s]' % ip
    return '%s:%d' % (ip, port)


def describe_targets(settings):
    """The targets in the settings of a haproxy, for people."""
    target = settings.get('target')
    names = sorted((settings.get('sni-targets') or {}).items())
    return ', '.join(
        ([target] if target else []) + ['%s@%s' % item for item in names]
    )


def parse_version(text):
    """(major, minor) from the output of haproxy -v, (0, 0) if it is not
    there."""
    match = _VERSION.search(text)
    return (int(match.group(1)), int(match.group(2))) if match else (0, 0)


class ServiceProxyManager(manager.Processes):
    file_prefix = c.SERVICE_FILE_PREFIX

    def _settings(self, port):
        """What a running haproxy has to match, as it is in its config. A
        key added here restarts the service proxies, and breaks their
        connections, when the agent is upgraded."""
        scfg = self.cfg.service_proxy
        settings = {
            'tcp-port': port.tcp_port,
            'target': scfg.target and format_target(scfg.target),
            'max-connections': scfg.max_connections,
            'max-connections-per-source': scfg.max_connections_per_source,
            'keepalive': [
                scfg.keepalive_idle,
                scfg.keepalive_interval,
                scfg.keepalive_count,
            ],
        }
        # Only when set: agents before this option did not write the key.
        if scfg.sni_targets:
            settings['sni-targets'] = {
                name: format_target(target)
                for name, target in scfg.sni_targets
            }
        return settings

    def settings(self, network_id):
        """The settings the haproxy of the network was started with; {} if
        they can not be read."""
        match = _SETTINGS_LINE.search(self.read_config(network_id) or '')
        try:
            return json.loads(match.group(1)) if match else {}
        except ValueError:
            return {}

    def is_current(self, port):
        return self.settings(port.network_id) == self._settings(port)

    def render(self, port, tune_keepalive):
        scfg = self.cfg.service_proxy
        settings = self._settings(port)
        return manager.render_template(
            manager.load_template(c.SERVICE_PROXY_TEMPLATE),
            settings=json.dumps(settings, sort_keys=True),
            network_id=port.network_id,
            netns=netns.SERVICE.ns_name(port.network_id),
            tcp_port=port.tcp_port,
            listen_fd='${%s}' % c.SERVICE_FD_ENV,
            target=settings['target'],
            sni_targets=sorted(settings.get('sni-targets', {}).items()),
            max_connections=scfg.max_connections,
            max_per_source=scfg.max_connections_per_source,
            tune_keepalive=tune_keepalive,
            keepalive_idle=scfg.keepalive_idle,
            keepalive_interval=scfg.keepalive_interval,
            keepalive_count=scfg.keepalive_count,
            pidfile=self.pid_path(port.network_id),
            user=self.cfg.haproxy.user,
            group=self.cfg.haproxy.group,
        )

    def start(self, port):
        network_id = port.network_id
        if self.pid(network_id) is not None:
            self.stop(network_id)
        binary = self.cfg.haproxy.binary
        scfg = self.cfg.service_proxy
        version = parse_version(utils.run([binary, '-v']))
        conf = self.conf_path(network_id)
        self.write_config(
            network_id,
            self.render(port, version >= c.HAPROXY_TCPKA_VERSION),
        )
        sock = self.nl.listen(
            netns.SERVICE.ns_name(network_id),
            port.tcp_port,
            c.SERVICE_LISTEN_BACKLOG,
            (
                scfg.keepalive_idle,
                scfg.keepalive_interval,
                scfg.keepalive_count,
            ),
        )
        # Only haproxy keeps the socket: without it the port is closed.
        try:
            inherit = {
                'pass_fds': (sock.fileno(),),
                'env': {c.SERVICE_FD_ENV: str(sock.fileno())},
            }
            utils.run([binary, '-c', '-q', '-f', conf], **inherit)
            LOG.info(
                'Starting service proxy of network %s: port %d to %s',
                network_id,
                port.tcp_port,
                describe_targets(self._settings(port)),
            )
            utils.run([binary, '-f', conf], **inherit)
        finally:
            sock.close()
