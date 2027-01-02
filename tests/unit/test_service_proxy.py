"""haproxy processes of the service proxies, and what the status and cleanup
commands do with them."""

import grp
import json
import os
import socket
from unittest import mock

import pytest

from ovirt_ovn_metadata_agent import __main__ as main
from ovirt_ovn_metadata_agent import utils
from ovirt_ovn_metadata_agent.haproxy import service
from ovirt_ovn_metadata_agent.network import netlink

from .fakes import NETWORK_ID
from .fakes import FakeNetlink
from .fakes import make_config
from .fakes import service_port

NS = 'ovnsvc-' + NETWORK_ID
HAPROXY = '/usr/sbin/haproxy'
V1_8 = 'HA-Proxy version 1.8.27-493ce0b 2020/11/06\n'
V2_8 = 'HAProxy version 2.8.14-c23fe91 2025/01/29 - https://haproxy.org/\n'


@pytest.fixture
def cfg(tmpdir):
    result = make_config(
        tmpdir, haproxy_group=grp.getgrgid(os.getgid()).gr_name
    )
    result.service_proxy.target = ('192.0.2.10', 9443)
    return result


@pytest.fixture
def nl():
    fake = FakeNetlink()
    fake.add_netns(NS)
    return fake


@pytest.fixture
def manager(cfg, nl):
    return service.ServiceProxyManager(cfg, nl=nl)


def start(manager, port, version=V2_8):
    """manager.start(port) with a fake haproxy; the calls of utils.run."""

    def run(cmd, **_kwargs):
        return version if cmd[1:] == ['-v'] else ''

    with mock.patch.object(utils, 'run', side_effect=run) as mocked:
        manager.start(port)
    return mocked.call_args_list


def config_lines(manager):
    text = manager.read_config(NETWORK_ID)
    return [' '.join(line.split()) for line in text.splitlines()]


def test_start(manager, nl):
    calls = start(manager, service_port(NETWORK_ID))
    conf = manager.conf_path(NETWORK_ID)
    assert os.path.basename(conf) == 'ovnsvc-%s.conf' % NETWORK_ID
    assert ('listen', NS, 9443, (30, 10, 3)) in nl.calls
    inherit = {'pass_fds': (40,), 'env': {'SERVICE_FD': '40'}}
    assert calls == [
        mock.call([HAPROXY, '-v']),
        mock.call([HAPROXY, '-c', '-q', '-f', conf], **inherit),
        mock.call([HAPROXY, '-f', conf], **inherit),
    ]
    # haproxy is in the host's namespace: the target is reachable there.
    assert nl.spawned == []
    assert nl.sockets[0].closed
    assert os.stat(conf).st_mode & 0o777 == 0o640


def test_config(manager, cfg):
    cfg.service_proxy.max_connections = 500
    cfg.service_proxy.max_connections_per_source = 20
    start(manager, service_port(NETWORK_ID))
    lines = config_lines(manager)
    for line in (
        'mode tcp',
        'maxconn 500',
        'bind "fd@${SERVICE_FD}"',
        'tcp-request connection reject if { sc0_conn_cur gt 20 }',
        'server target 192.0.2.10:9443',
        'option clitcpka',
        'option srvtcpka',
        'srvtcpka-idle 30s',
        'timeout client 24d',
        'timeout server 24d',
        'pidfile %s' % manager.pid_path(NETWORK_ID),
    ):
        assert line in lines
    assert len([x for x in lines if x.startswith(('server', 'bind'))]) == 2


def test_config_for_haproxy_1_8(manager):
    start(manager, service_port(NETWORK_ID), version=V1_8)
    lines = config_lines(manager)
    assert 'option srvtcpka' in lines
    assert not [line for line in lines if line.startswith('srvtcpka-')]


def test_ipv6_target(manager, cfg):
    cfg.service_proxy.target = ('2001:db8::1', 9443)
    start(manager, service_port(NETWORK_ID))
    assert 'server target [2001:db8::1]:9443' in config_lines(manager)


@pytest.mark.parametrize(
    'text, version', [(V1_8, (1, 8)), (V2_8, (2, 8)), ('?', (0, 0))]
)
def test_parse_version(text, version):
    assert service.parse_version(text) == version


def test_start_failure_closes_socket(manager, nl):
    error = utils.CommandError(['haproxy'], 1, 'bad')
    with mock.patch.object(utils, 'run', side_effect=[V2_8, error]):
        with pytest.raises(utils.CommandError):
            manager.start(service_port(NETWORK_ID))
    assert nl.sockets[0].closed


def test_is_current(manager, cfg):
    port = service_port(NETWORK_ID)
    assert not manager.is_current(port)
    start(manager, port)
    assert manager.is_current(port)
    # haproxy listens on every address of the namespace.
    assert manager.is_current(port._replace(cidrs=('10.0.0.9/24',)))
    assert not manager.is_current(service_port(NETWORK_ID, 8443))
    cfg.service_proxy.target = ('192.0.2.11', 9443)
    assert not manager.is_current(port)


def test_new_template_does_not_restart(manager):
    # An upgrade of the agent must not break connections.
    port = service_port(NETWORK_ID)
    start(manager, port)
    text = manager.read_config(NETWORK_ID)
    manager.write_config(NETWORK_ID, text.replace('retries', '# retries'))
    assert manager.is_current(port)


def test_settings_of_0_2_0_are_current(manager):
    # Without sni-targets the line is what agent 0.2.0 wrote.
    port = service_port(NETWORK_ID)
    start(manager, port)
    assert manager.read_config(NETWORK_ID).splitlines()[0] == (
        '# settings: {"keepalive": [30, 10, 3], "max-connections": 1024, '
        '"max-connections-per-source": 64, "target": "192.0.2.10:9443", '
        '"tcp-port": 9443}'
    )


SNI_TARGETS = (
    ('a.test', ('192.0.2.10', 9445)),
    ('b.test', ('2001:db8::1', 9446)),
)


def test_sni_targets(manager, cfg):
    port = service_port(NETWORK_ID)
    start(manager, port)
    assert not [line for line in config_lines(manager) if 'content' in line]
    cfg.service_proxy.sni_targets = SNI_TARGETS
    assert not manager.is_current(port)
    start(manager, port)
    assert manager.is_current(port)
    lines = config_lines(manager)
    proxy = lines[lines.index('listen service') :]
    assert [line for line in proxy if line and line[0] != '#'][5:] == [
        'tcp-request inspect-delay 5s',
        'acl known-name req.ssl_sni -i a.test',
        'acl known-name req.ssl_sni -i b.test',
        'tcp-request content accept if known-name',
        'use_backend sni-a.test if { req.ssl_sni -i a.test }',
        'use_backend sni-b.test if { req.ssl_sni -i b.test }',
        'server target 192.0.2.10:9443',
        'backend sni-a.test',
        'server target 192.0.2.10:9445',
        'backend sni-b.test',
        'server target [2001:db8::1]:9446',
    ]


def test_sni_targets_without_target(manager, cfg):
    cfg.service_proxy.target = None
    cfg.service_proxy.sni_targets = SNI_TARGETS[:1]
    start(manager, service_port(NETWORK_ID))
    lines = config_lines(manager)
    accept = lines.index('tcp-request content accept if known-name')
    assert lines[accept + 1] == 'tcp-request content reject'
    assert [line for line in lines if line.startswith('server')] == [
        'server target 192.0.2.10:9445'
    ]


def test_running_networks_are_apart_from_metadata(manager, cfg):
    metadata = main.haproxy_mod.HaproxyManager(cfg, None)
    with open(manager.pid_path(NETWORK_ID), 'w') as f:
        f.write('1\n')
    assert manager.running_networks() == [NETWORK_ID]
    assert metadata.running_networks() == []


def status(cfg, nl, capsys, desired=()):
    path = os.path.join(cfg.default.state_dir, 'status.json')
    with open(path, 'w') as f:
        json.dump(
            {
                'time': 0,
                'desired': [],
                'service_proxy': {
                    'desired': list(desired),
                    'pending_teardown': {},
                },
            },
            f,
        )
    with mock.patch.object(netlink, 'default', lambda: nl):
        assert main.cmd_status(cfg) == 0
    return capsys.readouterr().out


def test_status_target(cfg, nl, manager, capsys):
    start(manager, service_port(NETWORK_ID, 8443))
    with socket.socket() as server:
        server.bind(('127.0.0.1', 0))
        server.listen(1)
        cfg.service_proxy.target = server.getsockname()
        out = status(cfg, nl, capsys, [NETWORK_ID])
        target = '127.0.0.1:%d' % server.getsockname()[1]
        assert 'service proxy: target %s reachable\n' % target in out
    out = status(cfg, nl, capsys, [NETWORK_ID])
    assert 'service proxy: target %s NOT reachable (' % target in out
    row = [line for line in out.splitlines() if NETWORK_ID in line]
    assert len(row) == 1
    assert 'port 8443 to 192.0.2.10:9443' in row[0]


def test_status_sni_targets(cfg, nl, manager, capsys):
    cfg.service_proxy.target = None
    with socket.socket() as server:
        server.bind(('127.0.0.1', 0))
        cfg.service_proxy.sni_targets = (('a.test', server.getsockname()),)
        address = '127.0.0.1:%d' % server.getsockname()[1]
        start(manager, service_port(NETWORK_ID))
        out = status(cfg, nl, capsys, [NETWORK_ID])
        assert 'SNI a.test %s NOT reachable (' % address in out
        server.listen(1)
        out = status(cfg, nl, capsys, [NETWORK_ID])
    assert 'service proxy: SNI a.test %s reachable\n' % address in out
    assert 'port 9443 to a.test@%s\n' % address in out


def test_status_says_nothing_without_service_proxy(cfg, capsys):
    cfg.service_proxy.target = None
    assert 'service' not in status(cfg, FakeNetlink(), capsys)


def test_cleanup_removes_service_proxies(cfg, nl, manager, capsys):
    cfg.service_proxy.target = None
    start_cfg = make_config(haproxy_group=cfg.haproxy.group)
    start_cfg.default.state_dir = cfg.default.state_dir
    start_cfg.service_proxy.target = ('192.0.2.10', 9443)
    start(
        service.ServiceProxyManager(start_cfg, nl=nl), service_port(NETWORK_ID)
    )
    ovs = mock.Mock()
    ovs.list_ports.side_effect = lambda bridge, prefix: [
        name for name in ('ovp0123456789' + '0',) if name.startswith(prefix)
    ]
    with mock.patch.object(netlink, 'default', lambda: nl):
        with mock.patch.object(main, '_local_ovs', lambda cfg: ovs):
            assert main.cmd_cleanup(cfg) == 0
    assert NS not in nl.netns
    assert not os.path.exists(manager.conf_path(NETWORK_ID))
    ovs.del_port.assert_called_with('ovp01234567890')
    assert 'removed ' + NS in capsys.readouterr().out
