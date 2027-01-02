import types
import uuid
from unittest import mock

import pytest

from ovirt_ovn_metadata_agent.ovn import sb

from .fakes import NETWORK_ID
from .fakes import NETWORK_ID2

LOCAL = 'host-1'
REMOTE = 'host-2'


def row(**columns):
    columns.setdefault('uuid', uuid.uuid4())
    return types.SimpleNamespace(**columns)


class Tables(object):
    def __init__(self):
        self.tables = {
            'Chassis': types.SimpleNamespace(rows={}),
            'Datapath_Binding': types.SimpleNamespace(rows={}),
            'Port_Binding': types.SimpleNamespace(rows={}),
        }
        self.chassis = {}
        for name in (LOCAL, REMOTE):
            self.chassis[name] = self._add('Chassis', row(name=name))

    def _add(self, table, r):
        self.tables[table].rows[r.uuid] = r
        return r

    def datapath(self, network_id=None):
        ids = {'logical-switch': network_id} if network_id else {}
        return self._add('Datapath_Binding', row(external_ids=ids))

    def metadata_port(self, dp, network_id, mac='02:AA:BB:CC:DD:EE', **ids):
        external_ids = {
            'ovirt_network_id': network_id,
            'ovirt_metadata_cidrs': '10.0.0.2/24',
            'ovirt_mtu': '1442',
        }
        external_ids.update(ids)
        return self._add(
            'Port_Binding',
            row(
                type='localport',
                logical_port='ovnmeta-' + network_id,
                mac=['%s 10.0.0.2' % mac] if mac else [],
                datapath=dp,
                chassis=[],
                external_ids=external_ids,
            ),
        )

    def service_port(self, dp, network_id, **ids):
        external_ids = {
            'ovirt_device_owner': 'ovirt:service-proxy',
            'ovirt_network_id': network_id,
            'ovirt_service_proxy_cidrs': '10.0.0.3/24',
            'ovirt_service_proxy_port': '9443',
            'ovirt_mtu': '1442',
        }
        external_ids.update(ids)
        return self._add(
            'Port_Binding',
            row(
                type='localport',
                logical_port='ovnsvc-' + network_id,
                mac=['02:AA:BB:CC:DD:EF 10.0.0.3'],
                datapath=dp,
                chassis=[],
                external_ids=external_ids,
            ),
        )

    def vif(
        self, dp, name, mac, chassis=None, vnic='vnic-1', addresses='dynamic'
    ):
        return self._add(
            'Port_Binding',
            row(
                type='',
                logical_port=name,
                mac=['%s %s' % (mac, addresses)],
                datapath=dp,
                chassis=[self.chassis[chassis]] if chassis else [],
                external_ids={'ovirt_device_id': vnic},
            ),
        )


def monitor(tables):
    mon = sb.SouthboundMonitor('ssl:sb:6642', None, on_change=None)
    mon._read = lambda fn: fn(tables.tables)  # pylint: disable=W0212
    return mon


@pytest.fixture
def tables():
    return Tables()


def test_metadata_ports(tables):
    dp = tables.datapath(NETWORK_ID)
    tables.metadata_port(dp, NETWORK_ID)
    ports = monitor(tables).metadata_ports()
    assert ports == {
        NETWORK_ID: sb.MetadataPort(
            network_id=NETWORK_ID,
            logical_port='ovnmeta-' + NETWORK_ID,
            mac='02:aa:bb:cc:dd:ee',
            cidrs=('10.0.0.2/24',),
            mtu=1442,
            datapath=str(dp.uuid),
        )
    }


def test_metadata_port_network_from_port_when_datapath_has_none(tables):
    dp = tables.datapath()
    tables.metadata_port(dp, NETWORK_ID)
    tables.vif(dp, 'vm1', '56:6f:00:00:00:01', chassis=LOCAL)
    mon = monitor(tables)
    assert list(mon.metadata_ports()) == [NETWORK_ID]
    assert mon.local_vif_networks(LOCAL) == {NETWORK_ID}


def test_metadata_port_datapath_id_wins(tables):
    dp = tables.datapath(NETWORK_ID)
    tables.metadata_port(dp, NETWORK_ID, ovirt_network_id=NETWORK_ID2)
    assert list(monitor(tables).metadata_ports()) == [NETWORK_ID]


def test_metadata_port_without_mac_or_cidrs_skipped(tables, caplog):
    tables.metadata_port(tables.datapath(NETWORK_ID), NETWORK_ID, mac=None)
    tables.metadata_port(
        tables.datapath(NETWORK_ID2), NETWORK_ID2, ovirt_metadata_cidrs=''
    )
    mon = monitor(tables)
    assert mon.metadata_ports() == {}
    mon.metadata_ports()
    warnings = [r for r in caplog.records if 'skipped' in r.getMessage()]
    assert len(warnings) == 2


def test_service_ports(tables):
    dp = tables.datapath(NETWORK_ID)
    tables.service_port(dp, NETWORK_ID)
    mon = monitor(tables)
    assert mon.service_ports() == {
        NETWORK_ID: sb.ServicePort(
            network_id=NETWORK_ID,
            logical_port='ovnsvc-' + NETWORK_ID,
            mac='02:aa:bb:cc:dd:ef',
            cidrs=('10.0.0.3/24',),
            mtu=1442,
            datapath=str(dp.uuid),
            tcp_port=9443,
        )
    }
    assert mon.metadata_ports() == {}


def test_service_port_does_not_make_a_metadata_network(tables):
    # The vdsm hook changes VMs of metadata networks only.
    dp = tables.datapath(NETWORK_ID)
    tables.service_port(dp, NETWORK_ID)
    mac = '56:6f:00:00:00:01'
    tables.vif(dp, 'vm1', mac, chassis=LOCAL)
    mon = monitor(tables)
    assert mon.find_vifs_by_macs([mac]) == []
    tables.metadata_port(dp, NETWORK_ID)
    assert len(mon.find_vifs_by_macs([mac])) == 1
    assert list(mon.metadata_ports()) == list(mon.service_ports())


@pytest.mark.parametrize(
    'value', ['', '0', '65536', '-1', 'x', '9443 ssl', '9443\n', '\u0669']
)
def test_service_port_without_valid_tcp_port_skipped(tables, caplog, value):
    dp = tables.datapath(NETWORK_ID)
    tables.service_port(dp, NETWORK_ID, ovirt_service_proxy_port=value)
    mon = monitor(tables)
    assert mon.service_ports() == {}
    mon.service_ports()
    warnings = [r for r in caplog.records if 'skipped' in r.getMessage()]
    assert len(warnings) == 1


def test_other_localports_ignored(tables):
    dp = tables.datapath(NETWORK_ID)
    p = tables.metadata_port(dp, NETWORK_ID)
    p.logical_port = 'something-else'
    assert monitor(tables).metadata_ports() == {}


def test_local_vif_networks(tables):
    dp1 = tables.datapath(NETWORK_ID)
    dp2 = tables.datapath(NETWORK_ID2)
    tables.vif(dp1, 'vm1', '56:6f:00:00:00:01', chassis=LOCAL)
    tables.vif(dp2, 'vm2', '56:6f:00:00:00:02', chassis=REMOTE)
    tables.vif(dp2, 'vm3', '56:6f:00:00:00:03')
    assert monitor(tables).local_vif_networks(LOCAL) == {NETWORK_ID}


def test_local_vif_networks_additional_chassis(tables):
    dp = tables.datapath(NETWORK_ID)
    vif = tables.vif(dp, 'vm1', '56:6f:00:00:00:01', chassis=REMOTE)
    vif.additional_chassis = [tables.chassis[LOCAL]]
    assert monitor(tables).local_vif_networks(LOCAL) == {NETWORK_ID}


def test_find_vif_by_mac_dynamic_and_case(tables):
    dp = tables.datapath(NETWORK_ID)
    other = tables.datapath(NETWORK_ID2)
    tables.vif(dp, 'vm1', '56:6F:00:00:00:01', chassis=LOCAL, vnic='v1')
    tables.vif(other, 'vm2', '56:6f:00:00:00:01', chassis=LOCAL, vnic='v2')
    tables.metadata_port(dp, NETWORK_ID, mac='56:6f:00:00:00:01')
    found = monitor(tables).find_vif_by_mac(NETWORK_ID, '56:6f:00:00:00:01')
    assert found == [
        sb.VifPort(
            logical_port='vm1',
            mac='56:6f:00:00:00:01',
            chassis=LOCAL,
            vnic_id='v1',
            datapath=str(dp.uuid),
        )
    ]
    upper = monitor(tables).find_vif_by_mac(NETWORK_ID, '56:6F:00:00:00:01')
    assert [p.logical_port for p in upper] == ['vm1']


def test_find_vif_by_mac_does_not_filter_chassis(tables):
    dp = tables.datapath(NETWORK_ID)
    tables.vif(dp, 'vm1', '56:6f:00:00:00:01', chassis=REMOTE)
    tables.vif(dp, 'vm2', '56:6f:00:00:00:01')
    found = monitor(tables).find_vif_by_mac(NETWORK_ID, '56:6f:00:00:00:01')
    assert sorted((p.logical_port, p.chassis) for p in found) == [
        ('vm1', REMOTE),
        ('vm2', None),
    ]


@pytest.mark.parametrize(
    'addresses', ['10.0.0.5', '10.0.0.5 10.0.0.6 10.0.0.7']
)
def test_vif_with_static_addresses(tables, addresses):
    # ovirt-provider-ovn 1.5.0 writes "<MAC> <IP1> <IP2> ..." for a port
    # with several fixed IPs (docs/specs/multiple_fixed_ips.md there).
    dp = tables.datapath(NETWORK_ID)
    tables.metadata_port(dp, NETWORK_ID)
    tables.vif(
        dp, 'vm1', '56:6F:00:00:00:01', chassis=LOCAL, addresses=addresses
    )
    mon = monitor(tables)
    found = mon.find_vif_by_mac(NETWORK_ID, '56:6f:00:00:00:01')
    assert [(p.logical_port, p.mac) for p in found] == [
        ('vm1', '56:6f:00:00:00:01')
    ]
    assert mon.local_vif_macs(LOCAL) == {'56:6f:00:00:00:01'}
    assert [
        (net, p.logical_port)
        for net, p in mon.find_vifs_by_macs(['56:6f:00:00:00:01'])
    ] == [(NETWORK_ID, 'vm1')]


def test_not_connected_raises():
    mon = sb.SouthboundMonitor('tcp:sb:6642', None, on_change=None)
    with pytest.raises(sb.NotReady):
        mon.metadata_ports()
    assert not mon.is_connected()


def test_read_through_ovsdbapp_command(tables):
    # pylint: disable=protected-access
    dp = tables.datapath(NETWORK_ID)
    tables.metadata_port(dp, NETWORK_ID)
    mon = sb.SouthboundMonitor('tcp:sb:6642', None, on_change=None)
    lock = mock.MagicMock()
    mon._api = mock.Mock()
    mon._api.ovsdb_connection.lock = lock
    mon._api.idl.tables = tables.tables
    mon._idl = mock.Mock()
    mon._idl.has_ever_connected.return_value = True
    mon._idl._session.is_connected.return_value = False
    assert list(mon.metadata_ports()) == [NETWORK_ID]
    lock.__enter__.assert_called_once_with()
    assert not mon.is_connected()


def test_is_ssl():
    assert sb.is_ssl('ssl:a:6642')
    assert sb.is_ssl('tcp:a:6642,ssl:b:6642')
    assert not sb.is_ssl('tcp:a:6642')


def idl_row(table):
    """A row as RowEvent.matches() sees it (ovsdbapp 2+ logs its uuid)."""
    fake_row = mock.Mock()
    fake_row.uuid = uuid.uuid4()
    fake_row._table.columns = {}  # pylint: disable=W0212
    fake_row._table.name = table  # pylint: disable=W0212
    return fake_row


def test_change_event_calls_on_change():
    on_change = mock.Mock()
    event = sb.ChangeEvent('Port_Binding', on_change)
    fake_row = idl_row('Port_Binding')
    assert event.matches(event.ROW_UPDATE, fake_row)
    fake_row._table.name = 'Chassis_Private'  # pylint: disable=W0212
    assert not event.matches(event.ROW_UPDATE, fake_row)
    event.run(event.ROW_UPDATE, fake_row, None)
    on_change.assert_called_once_with()


def test_idl_watches_sb_tables():
    on_change = mock.Mock()
    with mock.patch.object(
        sb.connection.OvsdbIdl, '__init__', return_value=None
    ) as init:
        idl = sb.SbIdl('tcp:127.0.0.1:6642', 'helper', on_change)
    init.assert_called_once_with(
        'tcp:127.0.0.1:6642', 'helper', leader_only=False
    )
    for table in ('Chassis', 'Port_Binding', 'Datapath_Binding', 'Other'):
        matches = idl.notify_handler.matching_events(
            'update', idl_row(table), None
        )
        assert len(matches) == (0 if table == 'Other' else 1), table


def test_idl_notify_goes_to_handler():
    idl = sb.SbIdl.__new__(sb.SbIdl)
    idl.notify_handler = mock.Mock()
    idl.notify('update', 'row', 'old')
    idl.notify('update', 'row', 'old', 'extra-arg')
    assert idl.notify_handler.notify.call_args_list == [
        mock.call('update', 'row', 'old'),
        mock.call('update', 'row', 'old'),
    ]
