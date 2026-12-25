from unittest import mock

import pytest

from ovirt_ovn_metadata_agent.metadata import identity
from ovirt_ovn_metadata_agent.ovn import sb

from .fakes import NETWORK_ID

LOCAL = 'host-1'
MAC = '56:6f:00:00:00:01'
IP = '10.0.0.5'


def vif(name, chassis=LOCAL, vnic='vnic-1'):
    return sb.VifPort(
        logical_port=name,
        mac=MAC,
        chassis=chassis,
        vnic_id=vnic,
        datapath='dp',
    )


@pytest.fixture
def netns():
    fake = mock.Mock()
    fake.neighbor_mac.return_value = MAC
    return fake


@pytest.fixture
def sbmon():
    fake = mock.Mock()
    fake.find_vif_by_mac.return_value = [vif('vm1')]
    return fake


def resolver(sbmon, netns):
    return identity.IdentityResolver(sbmon, LOCAL, netns=netns)


def test_resolve(sbmon, netns):
    result = resolver(sbmon, netns).resolve(NETWORK_ID, IP)
    assert result == identity.Identity(
        network_id=NETWORK_ID,
        ip=IP,
        mac=MAC,
        logical_port='vm1',
        vnic_id='vnic-1',
    )
    netns.probe_neighbor.assert_not_called()
    sbmon.find_vif_by_mac.assert_called_once_with(NETWORK_ID, MAC)


def test_resolve_probes_missing_neighbor(sbmon, netns):
    netns.neighbor_mac.return_value = None
    netns.probe_neighbor.return_value = MAC
    result = resolver(sbmon, netns).resolve(NETWORK_ID, IP)
    assert result.mac == MAC
    netns.probe_neighbor.assert_called_once_with(NETWORK_ID, IP)


def test_resolve_no_mac(sbmon, netns):
    netns.neighbor_mac.return_value = None
    netns.probe_neighbor.return_value = None
    assert resolver(sbmon, netns).resolve(NETWORK_ID, IP) is None
    sbmon.find_vif_by_mac.assert_not_called()


def test_resolve_passes_port_security(sbmon, netns):
    port = vif('vm1')._replace(port_security=True)
    sbmon.find_vif_by_mac.return_value = [port]
    assert resolver(sbmon, netns).resolve(NETWORK_ID, IP).port_security


@pytest.mark.parametrize(
    'ports',
    [
        [],
        [vif('vm1', chassis='host-2')],
        [vif('vm1', chassis=None)],
        [vif('vm1'), vif('vm2')],
    ],
    ids=['no-port', 'other-chassis', 'unbound', 'two-ports'],
)
def test_resolve_rejects(sbmon, netns, ports):
    sbmon.find_vif_by_mac.return_value = ports
    assert resolver(sbmon, netns).resolve(NETWORK_ID, IP) is None


def test_resolve_picks_local_port(sbmon, netns):
    sbmon.find_vif_by_mac.return_value = [
        vif('vm-remote', chassis='host-2'),
        vif('vm-local'),
    ]
    result = resolver(sbmon, netns).resolve(NETWORK_ID, IP)
    assert result.logical_port == 'vm-local'


def test_resolve_invalid_ip(sbmon, netns):
    assert resolver(sbmon, netns).resolve(NETWORK_ID, '-I eth0') is None
    netns.neighbor_mac.assert_not_called()
