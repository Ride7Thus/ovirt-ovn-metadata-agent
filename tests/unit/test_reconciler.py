from unittest import mock

import pytest

from ovirt_ovn_metadata_agent.haproxy import keys
from ovirt_ovn_metadata_agent.network import netns as netns_mod
from ovirt_ovn_metadata_agent.network import reconciler
from ovirt_ovn_metadata_agent.ovn import sb as sb_mod

from .fakes import MAC
from .fakes import NETWORK_ID
from .fakes import NETWORK_ID2
from .fakes import make_config

CHASSIS = 'host-1'


def port(network_id):
    return sb_mod.MetadataPort(
        network_id=network_id,
        logical_port='ovnmeta-' + network_id,
        mac=MAC,
        cidrs=('10.0.0.2/24',),
        mtu=1442,
        datapath='dp-' + network_id,
    )


class FakeSb(object):
    def __init__(self):
        self.ports = {}
        self.local = set()
        self.ready = True

    def add(self, network_id, local=True):
        self.ports[network_id] = port(network_id)
        if local:
            self.local.add(network_id)

    def drop_local(self, network_id):
        self.local.discard(network_id)

    def metadata_ports(self):
        if not self.ready:
            raise sb_mod.NotReady('test')
        return dict(self.ports)

    def local_vif_networks(self, chassis_name):
        assert chassis_name == CHASSIS
        if not self.ready:
            raise sb_mod.NotReady('test')
        return set(self.local)

    def is_connected(self):
        return self.ready


class FakeNetns(object):
    veth_names = staticmethod(netns_mod.veth_names)

    def __init__(self):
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

    def start(self, network_id):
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
    e.netns = FakeNetns()
    e.haproxy = FakeHaproxy()
    e.ovs = mock.Mock()
    e.ovs.list_ports.return_value = []
    e.clock = Clock()
    e.rec = reconciler.Reconciler(
        e.cfg,
        e.sb,
        e.ovs,
        e.haproxy,
        CHASSIS,
        'br-int',
        netns=e.netns,
        clock=e.clock,
    )
    return e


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
    rec = reconciler.Reconciler(
        env.cfg,
        env.sb,
        env.ovs,
        env.haproxy,
        CHASSIS,
        'br-int',
        netns=env.netns,
        clock=env.clock,
    )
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
    assert env.rec.adopt_all() == [NETWORK_ID]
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
    own = netns_mod.veth_names(NETWORK_ID)[0]
    orphan = netns_mod.veth_names(NETWORK_ID2)[0]
    env.ovs.list_ports.return_value = [own, orphan, 'ovmfoo']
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
