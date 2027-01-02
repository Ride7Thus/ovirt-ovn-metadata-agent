"""OVN Southbound monitor.

The agent keeps an IDL replica of Chassis, Port_Binding and Datapath_Binding.
Row events only call on_change(); the reconciler reads what it needs through
the query methods. Queries run as read-only ovsdbapp commands, under the
connection lock that the IDL thread holds while applying updates, so they see
a consistent replica; they return plain tuples, not rows.

The IDL class forwards python-ovs notify() to an ovsdbapp RowEventHandler,
as neutron does. ovsdbapp 1.15 (el8) and 2.x have the same RowEvent and
RowEventHandler API; notify() accepts extra arguments in case a later
python-ovs passes them.
"""

import collections
import logging
import re
import threading

import ovs.stream
from ovsdbapp.backend.ovs_idl import command
from ovsdbapp.backend.ovs_idl import connection
from ovsdbapp.backend.ovs_idl import event as row_event
from ovsdbapp.backend.ovs_idl import idlutils
from ovsdbapp.schema.ovn_southbound import impl_idl

from .. import constants as c
from .. import utils

LOG = logging.getLogger(__name__)

MetadataPort = collections.namedtuple(
    'MetadataPort', 'network_id logical_port mac cidrs mtu datapath'
)
# The service proxy port of a network; tcp_port: what it listens on.
ServicePort = collections.namedtuple(
    'ServicePort', MetadataPort._fields + ('tcp_port',)
)
VifPort = collections.namedtuple(
    'VifPort', 'logical_port mac chassis vnic_id datapath port_security'
)
# port_security: Port_Binding.port_security is not empty.
VifPort.__new__.__defaults__ = (False,)
SslFiles = collections.namedtuple(
    'SslFiles', 'private_key certificate ca_cert'
)


class NotReady(Exception):
    """The SB replica is not available yet."""


def is_ssl(remote):
    return any(part.strip().startswith('ssl:') for part in remote.split(','))


def configure_ssl(ssl_files):
    ovs.stream.Stream.ssl_set_private_key_file(ssl_files.private_key)
    ovs.stream.Stream.ssl_set_certificate_file(ssl_files.certificate)
    ovs.stream.Stream.ssl_set_ca_cert_file(ssl_files.ca_cert)


def first_mac(row):
    """The MAC of a Port_Binding: the first token of its first mac entry.
    VM ports have "<MAC> dynamic", "<MAC> <IP>" or, with several fixed
    IPs, "<MAC> <IP1> <IP2> ..."; metadata ports have "<MAC> <IP>". The
    addresses are not used: clients are found by the MAC of their IP."""
    macs = getattr(row, 'mac', None) or []
    if not macs:
        return None
    tokens = macs[0].split()
    return tokens[0].lower() if tokens else None


def _ref(value):
    """An optional reference column holds a list of at most one row."""
    if isinstance(value, (list, tuple)):
        return value[0] if value else None
    return value


def _chassis_names(row):
    names = set()
    main = _ref(getattr(row, 'chassis', None))
    if main is not None:
        names.add(main.name)
    for extra in getattr(row, 'additional_chassis', None) or []:
        names.add(extra.name)
    return names


def _rows(tables, name):
    return list(tables[name].rows.values())


def _is_localport(row, prefix):
    return row.type == c.PORT_TYPE_LOCALPORT and row.logical_port.startswith(
        prefix
    )


def _is_vif(row):
    return row.type == c.PORT_TYPE_VIF


class _Snapshot(object):
    """Network ids of the datapaths, the metadata ports and the service
    proxy ports, computed from the IDL tables. Pure functions of the rows,
    so tests use plain objects."""

    def __init__(self, tables, warned):
        self.tables = tables
        self.port_bindings = _rows(tables, 'Port_Binding')
        self.network_of = {}
        for dp in _rows(tables, 'Datapath_Binding'):
            network_id = dp.external_ids.get(c.DP_EXT_ID_LOGICAL_SWITCH)
            if utils.is_network_id(network_id):
                self.network_of[dp.uuid] = network_id
        self.metadata = {}
        self.service = {}
        for row in self.port_bindings:
            if _is_localport(row, c.METADATA_PORT_PREFIX):
                ports = self.metadata
                port = self._localport(
                    row, warned, 'Metadata port', c.EXT_ID_METADATA_CIDRS
                )
            elif _is_localport(row, c.SERVICE_PORT_PREFIX):
                ports = self.service
                port = self._service_port(row, warned)
            else:
                continue
            if port is not None:
                ports[port.network_id] = port
                self.network_of.setdefault(row.datapath.uuid, port.network_id)

    def _service_port(self, row, warned):
        value = row.external_ids.get(c.EXT_ID_SERVICE_PORT, '')
        # The value goes into the haproxy config: digits only.
        tcp_port = int(value) if re.match(r'^[0-9]{1,5}\Z', value) else 0
        if not 1 <= tcp_port <= 65535:
            _warn_once(
                warned,
                row.logical_port,
                'Service proxy port %s has no valid '
                + c.EXT_ID_SERVICE_PORT
                + ', skipped',
            )
            return None
        port = self._localport(
            row, warned, 'Service proxy port', c.EXT_ID_SERVICE_CIDRS
        )
        if port is None:
            return None
        return ServicePort(*port, tcp_port=tcp_port)

    def _localport(self, row, warned, label, cidrs_key):
        """The MetadataPort of row; None, with a warning starting with
        label, if something is missing."""
        datapath = row.datapath
        network_id = self.network_of.get(datapath.uuid)
        if network_id is None:
            network_id = row.external_ids.get(c.EXT_ID_NETWORK_ID)
        if not utils.is_network_id(network_id):
            _warn_once(
                warned,
                row.logical_port,
                label + ' %s: no network id on its datapath',
            )
            return None
        mac = first_mac(row)
        cidrs = row.external_ids.get(cidrs_key, '').split()
        if not mac or not cidrs:
            _warn_once(
                warned,
                row.logical_port,
                label + ' %s has no MAC or ' + cidrs_key + ', skipped',
            )
            return None
        warned.discard(row.logical_port)
        mtu = row.external_ids.get(c.EXT_ID_MTU)
        try:
            mtu = int(mtu) if mtu else None
        except ValueError:
            mtu = None
        return MetadataPort(
            network_id=network_id,
            logical_port=row.logical_port,
            mac=mac,
            cidrs=tuple(cidrs),
            mtu=mtu,
            datapath=str(datapath.uuid),
        )

    def local_vif_networks(self, chassis_name):
        networks = set()
        for row in self.port_bindings:
            if not _is_vif(row) or chassis_name not in _chassis_names(row):
                continue
            network_id = self.network_of.get(row.datapath.uuid)
            if network_id is not None:
                networks.add(network_id)
        return networks

    def local_vif_macs(self, chassis_name):
        return set(
            first_mac(row)
            for row in self.port_bindings
            if _is_vif(row)
            and first_mac(row)
            and chassis_name in _chassis_names(row)
        )

    def find_vif_by_mac(self, network_id, mac):
        mac = mac.lower()
        result = []
        for row in self.port_bindings:
            if not _is_vif(row):
                continue
            if self.network_of.get(row.datapath.uuid) != network_id:
                continue
            if first_mac(row) != mac:
                continue
            result.append(_vif_port(row))
        return result

    def find_vifs_by_macs(self, macs):
        """[(network_id, VifPort)] of VM ports with one of macs in networks
        that have a metadata port."""
        wanted = set(mac.lower() for mac in macs)
        result = []
        for row in self.port_bindings:
            if not _is_vif(row) or first_mac(row) not in wanted:
                continue
            network_id = self.network_of.get(row.datapath.uuid)
            if network_id in self.metadata:
                result.append((network_id, _vif_port(row)))
        return result


def _vif_port(row):
    chassis = _ref(row.chassis)
    return VifPort(
        logical_port=row.logical_port,
        mac=first_mac(row),
        chassis=chassis.name if chassis is not None else None,
        vnic_id=row.external_ids.get(c.EXT_ID_DEVICE_ID),
        datapath=str(row.datapath.uuid),
        port_security=bool(getattr(row, 'port_security', None)),
    )


def _warn_once(warned, key, message):
    if key not in warned:
        warned.add(key)
        LOG.warning(message, key)


class SouthboundMonitor(object):
    def __init__(self, remote, ssl_files, on_change, timeout=60, retry_max=60):
        """timeout: of OVSDB commands; retry_max: the longest pause between
        connection attempts (seconds)."""
        self.remote = remote
        self.ssl_files = ssl_files
        self.on_change = on_change
        self.timeout = timeout
        self.retry_max = retry_max
        self._api = None
        self._idl = None
        self._warned = set()
        self._stopped = threading.Event()
        self._thread = None

    def start(self):
        """Connect in a background thread, retrying until it succeeds;
        on_change() is called for the initial rows."""
        self._thread = threading.Thread(
            target=self._connect_loop, name='sb-connect', daemon=True
        )
        self._thread.start()

    def stop(self):
        self._stopped.set()
        if self._api is not None:
            try:
                self._api.ovsdb_connection.stop(timeout=5)
            except Exception:  # pylint: disable=broad-except
                LOG.debug('Stopping the SB connection failed', exc_info=True)

    def _changed(self):
        if self.on_change is not None:
            self.on_change()

    def _connect_loop(self):
        delay = 1
        while not self._stopped.is_set():
            try:
                self._connect()
                LOG.info('Connected to OVN SB %s', self.remote)
                self._changed()
                return
            except Exception as e:  # pylint: disable=broad-except
                LOG.warning(
                    'Can not connect to OVN SB %s: %s; retrying in %s s',
                    self.remote,
                    e,
                    delay,
                )
            if self._stopped.wait(delay):
                return
            delay = min(delay * 2, self.retry_max)

    def _connect(self):
        if is_ssl(self.remote):
            configure_ssl(self.ssl_files)
        if self._idl is None:
            helper = idlutils.get_schema_helper(self.remote, c.SB_SCHEMA)
            for table in c.SB_TABLES:
                helper.register_table(table)
            self._idl = SbIdl(self.remote, helper, self._changed)
        if self._api is None:
            conn = connection.Connection(self._idl, self.timeout)
            self._api = impl_idl.OvnSbApiIdlImpl(conn, start=False)
        self._api.start_connection(self._api.ovsdb_connection)

    def is_connected(self):
        """The SB session is up now."""
        idl = self._idl
        if self._api is None or idl is None:
            return False
        session = getattr(idl, '_session', None)
        return bool(session is not None and session.is_connected())

    def is_ready(self):
        """The replica has been loaded at least once. While the session
        reconnects, the last loaded state stays readable."""
        idl = self._idl
        return bool(
            self._api is not None
            and idl is not None
            and idl.has_ever_connected()
        )

    def _read(self, fn):
        """Run fn(tables) under the connection lock (held by the IDL thread
        while it applies updates) and return its result."""
        if not self.is_ready():
            raise NotReady('no data from OVN SB %s yet' % self.remote)
        return ReadCommand(self._api, fn).execute(check_error=True)

    def _snapshot(self, fn):
        warned = self._warned
        return self._read(lambda tables: fn(_Snapshot(tables, warned)))

    def metadata_ports(self):
        """{network_id: MetadataPort} for Port_Binding type=localport,
        logical_port startswith 'ovnmeta-'. network_id from
        Datapath_Binding.external_ids:logical-switch, fallback to
        external_ids:ovirt_network_id. Ports without MAC or cidrs are
        skipped (logged once)."""
        return self._snapshot(lambda snap: dict(snap.metadata))

    def service_ports(self):
        """{network_id: ServicePort} for Port_Binding type=localport,
        logical_port startswith 'ovnsvc-'; like metadata_ports(), and
        ports without a valid TCP port are skipped too."""
        return self._snapshot(lambda snap: dict(snap.service))

    def local_vif_networks(self, chassis_name):
        """set(network_id) of datapaths having Port_Binding type='' bound
        to this chassis."""
        return self._snapshot(
            lambda snap: snap.local_vif_networks(chassis_name)
        )

    def find_vif_by_mac(self, network_id, mac):
        """List[VifPort] in the network whose mac[0].split()[0] == mac
        (case-insensitive). Do not filter by chassis here."""
        return self._snapshot(
            lambda snap: snap.find_vif_by_mac(network_id, mac)
        )

    def local_vif_macs(self, chassis_name):
        """set(mac) of the VM ports bound to this chassis, any network."""
        return self._snapshot(lambda snap: snap.local_vif_macs(chassis_name))

    def find_vifs_by_macs(self, macs):
        """[(network_id, VifPort)] of VM ports with one of macs in networks
        with a metadata port, on any chassis."""
        return self._snapshot(lambda snap: snap.find_vifs_by_macs(macs))


class ChangeEvent(row_event.RowEvent):
    """Any change of a row of table calls on_change()."""

    def __init__(self, table, on_change):
        super().__init__(
            (self.ROW_CREATE, self.ROW_UPDATE, self.ROW_DELETE), table, None
        )
        self.on_change = on_change

    def run(self, event, row, old):
        self.on_change()


class SbIdl(connection.OvsdbIdl):
    """IDL whose row notifications go to a RowEventHandler."""

    def __init__(self, remote, helper, on_change):
        self.notify_handler = row_event.RowEventHandler()
        self.notify_handler.watch_events(
            [ChangeEvent(table, on_change) for table in c.SB_TABLES]
        )
        try:
            super().__init__(remote, helper, leader_only=False)
        except TypeError:
            super().__init__(remote, helper)

    def notify(self, event, row, updates=None, *args, **kwargs):
        # pylint: disable=keyword-arg-before-vararg,unused-argument
        self.notify_handler.notify(event, row, updates)


class ReadCommand(command.ReadOnlyCommand):
    """Runs fn(idl.tables) under the connection lock; the result is fn's."""

    def __init__(self, api, fn):
        super().__init__(api)
        self.fn = fn

    def run_idl(self, txn):
        self.result = self.fn(self.api.idl.tables)
