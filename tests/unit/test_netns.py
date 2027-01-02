from unittest import mock

import pytest

from ovirt_ovn_metadata_agent.network import netns

from .fakes import MAC
from .fakes import NETWORK_ID
from .fakes import FakeNetlink

NS = 'ovnmeta-' + NETWORK_ID
VETH0 = 'ovm6f1b3c2a9d0'
VETH1 = 'ovm6f1b3c2a9d1'


@pytest.fixture
def nl():
    fake = FakeNetlink()
    with mock.patch.object(netns.netlink, 'default', lambda: fake):
        yield fake


@pytest.fixture
def ovs():
    return mock.Mock()


def ensure(ovs, cidrs=('10.0.0.2/24',), mtu=1442):
    return netns.METADATA.ensure(
        NETWORK_ID, MAC, list(cidrs), mtu, ovs, 'br-int'
    )


def test_veth_names():
    host, peer = netns.METADATA.veth_names(NETWORK_ID)
    assert (host, peer) == (VETH0, VETH1)
    for name in (host, peer):
        assert len(name) <= 15
        assert '-' not in name
    assert host.endswith('0') and peer.endswith('1')


def test_ensure_on_empty_host(nl, ovs):
    ensure(ovs)
    assert nl.changes() == [
        ('add_netns', NS),
        ('add_veth', VETH0, VETH1),
        ('move_link', VETH1, NS),
        ('set_link', VETH0, None, 'up'),
        ('set_link', VETH1, NS, 'address', MAC),
        ('set_link', VETH0, None, 'mtu', 1442),
        ('set_link', VETH1, NS, 'mtu', 1442),
        ('set_link', VETH1, NS, 'up'),
        ('add_address', VETH1, '10.0.0.2/24', NS),
        ('add_address', VETH1, '169.254.169.254/32', NS),
        ('set_link', 'lo', NS, 'up'),
    ]
    ovs.ensure_port.assert_called_once_with(
        'br-int', VETH0, iface_id='ovnmeta-' + NETWORK_ID
    )
    assert nl.link_table[NS][VETH1]['address'] == MAC
    assert VETH1 not in nl.link_table[None]


def test_ensure_reports_created_netns(nl, ovs):
    args = (NETWORK_ID, MAC, [], None, ovs, 'br-int')
    assert netns.METADATA.ensure(*args) is True
    assert netns.METADATA.ensure(*args) is False


def test_ensure_again_changes_nothing(nl, ovs):
    ensure(ovs)
    nl.calls = []
    ensure(ovs)
    assert nl.calls
    assert nl.changes() == []


def test_ensure_without_mtu_keeps_mtu(nl, ovs):
    ensure(ovs, mtu=None)
    assert not [c for c in nl.changes() if 'mtu' in c]


def test_ensure_normalizes_addresses(nl, ovs):
    ensure(ovs, cidrs=['2001:db8::2/64'])
    nl.calls = []
    ensure(ovs, cidrs=['2001:DB8:0::2/64'])
    assert nl.changes() == []


def test_ensure_replaces_changed_cidrs(nl, ovs):
    ensure(ovs, cidrs=['10.0.0.2/24'])
    nl.calls = []
    ensure(ovs, cidrs=['10.0.1.2/24'])
    assert nl.changes() == [
        ('del_address', VETH1, '10.0.0.2/24', NS),
        ('add_address', VETH1, '10.0.1.2/24', NS),
    ]
    assert nl.address_table[(NS, VETH1)] == {
        '10.0.1.2/24',
        '169.254.169.254/32',
    }


def test_ensure_recreates_missing_veth(nl, ovs):
    ensure(ovs)
    del nl.link_table[None][VETH0]
    del nl.link_table[NS][VETH1]
    nl.calls = []
    ensure(ovs)
    assert ('add_veth', VETH0, VETH1) in nl.changes()
    assert VETH1 in nl.link_table[NS]


def test_ensure_moves_peer_left_on_host(nl, ovs):
    nl.add_netns(NS)
    nl.add_veth(VETH0, VETH1)
    nl.calls = []
    ensure(ovs)
    assert ('move_link', VETH1, NS) in nl.changes()
    assert ('add_veth', VETH0, VETH1) not in nl.changes()


def test_remove(nl, ovs):
    ensure(ovs)
    nl.calls = []
    netns.METADATA.remove(NETWORK_ID, ovs)
    ovs.del_port.assert_called_once_with(VETH0)
    assert nl.changes() == [('del_link', VETH0, None), ('del_netns', NS)]


def test_remove_when_already_gone(nl, ovs):
    netns.METADATA.remove(NETWORK_ID, ovs)
    assert nl.changes() == []


def test_network_namespaces_ignores_foreign_names(nl):
    for name in (NS, 'ovnmeta-not-a-uuid', 'qrouter-1'):
        nl.add_netns(name)
    assert netns.METADATA.network_namespaces() == [NETWORK_ID]


def test_neighbor_mac(nl):
    nl.neighbors[(NS, VETH1, '10.0.0.5')] = '56:6f:00:00:00:01'
    assert netns.neighbor_mac(NETWORK_ID, '10.0.0.5') == '56:6f:00:00:00:01'
    assert netns.neighbor_mac(NETWORK_ID, '10.0.0.6') is None


def test_probe_neighbor_solicits_and_waits(nl):
    def solicit(ip, ns=None):
        nl.neighbors[(ns, VETH1, ip)] = '56:6f:00:00:00:01'

    nl.solicit = solicit
    assert (
        netns.probe_neighbor(NETWORK_ID, '10.0.0.5', timeout=0.5)
        == '56:6f:00:00:00:01'
    )


def test_probe_neighbor_gives_up(nl):
    assert netns.probe_neighbor(NETWORK_ID, '10.0.0.5', timeout=0.1) is None
    assert nl.solicited == [(NS, '10.0.0.5')]


def test_probe_neighbor_ignores_errors(nl):
    nl.solicit = mock.Mock(side_effect=OSError(1, 'denied'))
    assert netns.probe_neighbor(NETWORK_ID, '10.0.0.5', timeout=0.1) is None


def test_service_namespace_beside_metadata(nl, ovs):
    ensure(ovs)
    nl.calls = []
    args = (NETWORK_ID, '02:00:00:00:00:03', ['10.0.0.3/24'], 1442, ovs)
    assert netns.SERVICE.ensure(*args, bridge='br-int') is True
    ns = 'ovnsvc-' + NETWORK_ID
    host, peer = 'ovp6f1b3c2a9d0', 'ovp6f1b3c2a9d1'
    assert nl.link_table[ns][peer]['address'] == '02:00:00:00:00:03'
    # No 169.254.169.254: metadata is another namespace.
    assert nl.address_table[(ns, peer)] == {'10.0.0.3/24'}
    ovs.ensure_port.assert_called_with('br-int', host, iface_id=ns)
    assert NS not in str(nl.changes())

    netns.SERVICE.remove(NETWORK_ID, ovs)
    assert netns.SERVICE.network_namespaces() == []
    assert netns.METADATA.network_namespaces() == [NETWORK_ID]
    assert host not in nl.link_table[None]
    assert VETH0 in nl.link_table[None]


def test_ovs_ports_of_each_kind(ovs):
    ports = [VETH0, 'ovp6f1b3c2a9d0', 'ovpfoo', 'ovmfoo', 'vnet0']
    ovs.list_ports.side_effect = lambda bridge, prefix: [
        name for name in ports if name.startswith(prefix)
    ]
    assert netns.METADATA.ovs_ports(ovs, 'br-int') == [VETH0]
    assert netns.SERVICE.ovs_ports(ovs, 'br-int') == ['ovp6f1b3c2a9d0']
