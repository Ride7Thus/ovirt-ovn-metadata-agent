import json
from unittest import mock

import pytest

from ovirt_ovn_metadata_agent.haproxy import keys
from ovirt_ovn_metadata_agent.network import netns as netns_mod
from ovirt_ovn_metadata_agent.network import reconciler
from ovirt_ovn_metadata_agent.ovn import sb as sb_mod

from .fakes import NETWORK_ID
from .fakes import NETWORK_ID2
from .fakes import make_config
from .fakes import metadata_port
from .fakes import service_port

CHASSIS = 'host-1'


class FakeSb(object):
    def __init__(self):
        self.ports = {}
        self.services = {}
        self.local = set()
        self.ready = True

    def add(self, network_id, local=True):
        self.ports[network_id] = metadata_port(network_id)
        if local:
            self.local.add(network_id)

    def add_service(self, network_id, tcp_port=9443):
        self.services[network_id] = service_port(network_id, tcp_port)
        self.local.add(network_id)

    def drop_local(self, network_id):
        self.local.discard(network_id)

    def metadata_ports(self):
        if not self.ready:
            raise sb_mod.NotReady('test')
        return dict(self.ports)

    def service_ports(self):
        if not self.ready:
            raise sb_mod.NotReady('test')
        return dict(self.services)

    def local_vif_networks(self, chassis_name):
        assert chassis_name == CHASSIS
        if not self.ready:
            raise sb_mod.NotReady('test')
        return set(self.local)

    def is_connected(self):
        return self.ready


class FakeNetns(object):
    def __init__(self, real):
        self.veth_names = real.veth_names
        self.ovs_ports = real.ovs_ports
        self.namespaces = set()
        self.ensure_calls = []
        self.remove_calls = []
        self.fail = set()

    def network_namespaces(self):
        return sorted(self.namespaces)

    def ensure(self, network_id, mac, cidrs, mtu, ovs, bridge):
        self.ensure_calls.append(network_id)
        if network_id in self.fail:
            raise RuntimeError('boom')
        created = network_id not in self.namespaces
        self.namespaces.add(network_id)
        return created

    def remove(self, network_id, ovs):
        self.remove_calls.append(network_id)
        self.namespaces.discard(network_id)


class FakeHaproxy(object):
    def __init__(self):
        self.keystore = keys.KeyStore()
        self.running = set()
        self.started = []
        self.stopped = []
        self.adoptable = set()

    def is_running(self, network_id):
        return network_id in self.running

    def running_networks(self):
        return sorted(self.running)

    def is_current(self, port):
        return self.keystore.has(port.network_id)

    def start(self, port):
        network_id = port.network_id
        self.started.append(network_id)
        self.running.add(network_id)
        self.keystore.set(network_id, 'key')

    def stop(self, network_id):
        self.stopped.append(network_id)
        self.running.discard(network_id)
        self.keystore.remove(network_id)

    def adopt(self, network_id):
        if network_id in self.adoptable:
            self.keystore.set(network_id, 'key')
            return True
        return False


class FakeServiceProxy(FakeHaproxy):
    """Current while it runs with the TCP port of the port."""

    def __init__(self):
        super().__init__()
        self.tcp_ports = {}

    def is_current(self, port):
        return self.tcp_ports.get(port.network_id) == port.tcp_port

    def start(self, port):
        super().start(port)
        self.tcp_ports[port.network_id] = port.tcp_port


class Clock(object):
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def env(tmpdir):
    class Env(object):
        pass

    e = Env()
    e.cfg = make_config(tmpdir)
    e.sb = FakeSb()
    e.netns = FakeNetns(netns_mod.METADATA)
    e.service_netns = FakeNetns(netns_mod.SERVICE)
    e.haproxy = FakeHaproxy()
    e.service = FakeServiceProxy()
    e.ovs = mock.Mock()
    e.ovs.list_ports.return_value = []
    e.clock = Clock()
    e.rec = make_reconciler(e)
    return e


def make_reconciler(e):
    return reconciler.Reconciler(
        e.cfg,
        e.sb,
        e.ovs,
        e.haproxy,
        CHASSIS,
        'br-int',
        e.service,
        netns=e.netns,
        service_netns=e.service_netns,
        clock=e.clock,
    )


def test_new_network_is_provisioned(env):
    env.sb.add(NETWORK_ID)
    assert env.rec.sync_once()
    assert env.netns.ensure_calls == [NETWORK_ID]
    assert env.haproxy.started == [NETWORK_ID]


def test_network_without_local_vms_is_not_provisioned(env):
    env.sb.add(NETWORK_ID, local=False)
    env.rec.sync_once()
    assert env.netns.ensure_calls == []
    assert env.haproxy.started == []


def test_provision_mode_all(env):
    env.cfg.default.provision_mode = 'all'
    rec = make_reconciler(env)
    env.sb.add(NETWORK_ID, local=False)
    rec.sync_once()
    assert env.haproxy.started == [NETWORK_ID]


def test_running_network_is_not_restarted(env):
    env.sb.add(NETWORK_ID)
    env.rec.sync_once()
    env.rec.sync_once()
    assert env.haproxy.started == [NETWORK_ID]
    assert env.netns.ensure_calls == [NETWORK_ID, NETWORK_ID]


def test_removed_network_waits_for_grace(env):
    env.sb.add(NETWORK_ID)
    env.rec.sync_once()
    env.sb.drop_local(NETWORK_ID)

    env.rec.sync_once()
    env.clock.now += 59
    env.rec.sync_once()
    assert env.haproxy.stopped == []
    assert env.netns.remove_calls == []

    env.clock.now += 1
    env.rec.sync_once()
    assert env.haproxy.stopped == [NETWORK_ID]
    assert env.netns.remove_calls == [NETWORK_ID]


def test_network_back_before_grace_is_kept(env):
    env.sb.add(NETWORK_ID)
    env.rec.sync_once()
    env.sb.drop_local(NETWORK_ID)
    env.rec.sync_once()
    env.clock.now += 30
    env.sb.add(NETWORK_ID)
    env.rec.sync_once()
    env.sb.drop_local(NETWORK_ID)
    env.clock.now += 40
    env.rec.sync_once()
    assert env.haproxy.stopped == []
    assert env.netns.remove_calls == []
    assert env.haproxy.started == [NETWORK_ID]


def test_startup_adopts_running_haproxy(env):
    env.haproxy.running.add(NETWORK_ID)
    env.haproxy.adoptable.add(NETWORK_ID)
    env.netns.namespaces.add(NETWORK_ID)
    env.sb.add(NETWORK_ID)
    adopted = {'metadata': [NETWORK_ID], 'service proxy': []}
    assert env.rec.adopt_all() == adopted
    env.rec.sync_once()
    assert env.haproxy.started == []
    assert env.haproxy.stopped == []


def test_recreated_netns_restarts_haproxy(env):
    env.sb.add(NETWORK_ID)
    env.rec.sync_once()
    env.netns.namespaces.discard(NETWORK_ID)
    env.clock.now += 120
    env.rec.sync_once()
    assert env.haproxy.stopped == [NETWORK_ID]
    assert env.haproxy.started == [NETWORK_ID, NETWORK_ID]


def test_running_haproxy_with_unknown_key_is_restarted(env):
    env.haproxy.running.add(NETWORK_ID)
    env.sb.add(NETWORK_ID)
    env.rec.adopt_all()
    env.rec.sync_once()
    assert env.haproxy.started == [NETWORK_ID]


def test_error_in_one_network_does_not_stop_others(env):
    env.sb.add(NETWORK_ID)
    env.sb.add(NETWORK_ID2)
    env.netns.fail.add(sorted([NETWORK_ID, NETWORK_ID2])[0])
    env.rec.sync_once()
    good = sorted([NETWORK_ID, NETWORK_ID2])[1]
    assert env.haproxy.started == [good]


def test_teardown_error_does_not_stop_others(env):
    env.sb.add(NETWORK_ID)
    env.sb.add(NETWORK_ID2)
    env.rec.sync_once()
    env.sb.drop_local(NETWORK_ID)
    env.sb.drop_local(NETWORK_ID2)
    env.rec.sync_once()
    env.clock.now += 60
    first = sorted([NETWORK_ID, NETWORK_ID2])[0]
    original_stop = env.haproxy.stop

    def stop(network_id):
        if network_id == first:
            raise RuntimeError('boom')
        original_stop(network_id)

    env.haproxy.stop = stop
    env.rec.sync_once()
    assert env.netns.remove_calls == [sorted([NETWORK_ID, NETWORK_ID2])[1]]


def test_sb_not_ready_tears_nothing_down(env):
    env.sb.add(NETWORK_ID)
    env.rec.sync_once()
    env.sb.ready = False
    env.clock.now += 3600
    assert not env.rec.sync_once()
    env.clock.now += 3600
    env.rec.sync_once()
    assert env.haproxy.stopped == []
    assert env.netns.remove_calls == []


def test_dead_haproxy_restarted_with_backoff(env):
    env.sb.add(NETWORK_ID)
    env.rec.sync_once()
    starts = [env.clock.now]
    for _ in range(40):
        env.haproxy.running.discard(NETWORK_ID)
        env.clock.now += 0.5
        before = len(env.haproxy.started)
        env.rec.sync_once()
        if len(env.haproxy.started) > before:
            starts.append(env.clock.now)
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    assert gaps == sorted(gaps)
    assert gaps[0] >= 1
    assert gaps[-1] > gaps[0]


def test_backoff_resets_after_stable_run(env):
    env.sb.add(NETWORK_ID)
    env.rec.sync_once()
    for _ in range(3):
        env.haproxy.running.discard(NETWORK_ID)
        env.clock.now += 60
        env.rec.sync_once()
    env.clock.now += 60
    env.rec.sync_once()
    for _ in range(2):
        env.haproxy.running.discard(NETWORK_ID)
        env.clock.now += 1
        env.rec.sync_once()
    assert len(env.haproxy.started) == 6


def test_orphan_ovs_ports_removed(env):
    env.sb.add(NETWORK_ID)
    own = netns_mod.METADATA.veth_names(NETWORK_ID)[0]
    orphan = netns_mod.METADATA.veth_names(NETWORK_ID2)[0]
    env.ovs.list_ports.side_effect = lambda bridge, prefix: [
        name
        for name in (own, orphan, 'ovmfoo', 'ovpfoo')
        if name.startswith(prefix)
    ]
    env.rec.sync_once()
    env.ovs.del_port.assert_called_once_with(orphan)


def test_stale_namespace_removed_after_grace(env):
    env.netns.namespaces.add(NETWORK_ID2)
    env.rec.sync_once()
    env.clock.now += 60
    env.rec.sync_once()
    assert env.netns.remove_calls == [NETWORK_ID2]


def test_status_file(env, tmpdir):
    env.sb.add(NETWORK_ID)
    env.rec.sync_once()
    text = tmpdir.join(reconciler.STATUS_FILE).read()
    assert NETWORK_ID in text
    assert '"sb_connected": true' in text


def test_next_wait_follows_grace_deadline(env):
    env.sb.add(NETWORK_ID)
    env.rec.sync_once()
    env.sb.drop_local(NETWORK_ID)
    env.rec.sync_once()
    env.clock.now += 20
    assert env.rec._next_wait() == pytest.approx(40)  # noqa


@pytest.fixture
def svc(env):
    """env with the service proxy turned on."""
    env.cfg.service_proxy.target = ('192.0.2.10', 9443)
    return env


def test_service_proxy_is_off_without_target(env):
    env.sb.add_service(NETWORK_ID)
    env.rec.sync_once()
    assert env.service_netns.ensure_calls == []
    assert env.service.started == []


def test_service_proxy_with_sni_targets_only(env):
    env.cfg.service_proxy.sni_targets = (('a.test', ('192.0.2.10', 9445)),)
    env.sb.add_service(NETWORK_ID)
    env.rec.sync_once()
    assert env.service.started == [NETWORK_ID]


def test_service_proxy_without_metadata(svc):
    svc.sb.add_service(NETWORK_ID)
    svc.rec.sync_once()
    svc.rec.sync_once()
    assert svc.service.started == [NETWORK_ID]
    assert svc.service_netns.namespaces == {NETWORK_ID}
    assert svc.haproxy.started == []
    assert svc.netns.namespaces == set()


def test_metadata_without_service_proxy(svc):
    svc.sb.add(NETWORK_ID)
    svc.rec.sync_once()
    assert svc.haproxy.started == [NETWORK_ID]
    assert svc.service.started == []


def test_service_port_gone_keeps_metadata(svc):
    svc.sb.add(NETWORK_ID)
    svc.sb.add_service(NETWORK_ID)
    svc.rec.sync_once()
    svc.sb.services.clear()
    svc.rec.sync_once()
    assert svc.service.stopped == []
    svc.clock.now += 60
    svc.rec.sync_once()
    assert svc.service.stopped == [NETWORK_ID]
    assert svc.service_netns.remove_calls == [NETWORK_ID]
    assert svc.haproxy.stopped == []
    assert svc.netns.remove_calls == []


def test_service_tcp_port_change_restarts_only_that_proxy(svc):
    svc.sb.add(NETWORK_ID)
    svc.sb.add_service(NETWORK_ID)
    svc.sb.add_service(NETWORK_ID2)
    svc.rec.sync_once()
    svc.clock.now += 120
    svc.sb.add_service(NETWORK_ID, tcp_port=8443)
    svc.rec.sync_once()
    assert svc.service.tcp_ports == {NETWORK_ID: 8443, NETWORK_ID2: 9443}
    assert sorted(svc.service.started) == sorted(
        [NETWORK_ID, NETWORK_ID2, NETWORK_ID]
    )
    assert svc.haproxy.started == [NETWORK_ID]


def test_agent_restart_keeps_service_proxy(svc):
    svc.sb.add_service(NETWORK_ID)
    svc.rec.sync_once()
    rec = make_reconciler(svc)
    rec.adopt_all()
    rec.sync_once()
    assert svc.service.started == [NETWORK_ID]
    assert svc.service.stopped == []


def test_target_removed_tears_service_proxy_down(svc):
    svc.sb.add(NETWORK_ID)
    svc.sb.add_service(NETWORK_ID)
    svc.rec.sync_once()
    svc.cfg.service_proxy.target = None
    rec = make_reconciler(svc)
    rec.sync_once()
    svc.clock.now += 60
    rec.sync_once()
    assert svc.service.stopped == [NETWORK_ID]
    assert svc.haproxy.stopped == []


def test_service_proxy_error_does_not_stop_metadata(svc):
    svc.sb.add(NETWORK_ID)
    svc.sb.add_service(NETWORK_ID)
    svc.service_netns.fail.add(NETWORK_ID)
    svc.netns.fail.add(NETWORK_ID2)
    svc.sb.add(NETWORK_ID2)
    svc.sb.add_service(NETWORK_ID2)
    svc.rec.sync_once()
    assert svc.haproxy.started == [NETWORK_ID]
    assert svc.service.started == [NETWORK_ID2]


def test_status_file_of_service_proxy(svc, tmpdir):
    svc.sb.add(NETWORK_ID)
    svc.sb.add_service(NETWORK_ID2)
    svc.rec.sync_once()
    status = json.loads(tmpdir.join(reconciler.STATUS_FILE).read())
    assert status['desired'] == [NETWORK_ID]
    assert status['service_proxy'] == {
        'desired': [NETWORK_ID2],
        'pending_teardown': {},
    }
