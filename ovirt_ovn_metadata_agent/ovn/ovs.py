"""The local Open_vSwitch database: chassis name, SB address, integration
bridge, and the host ends of the metadata veth pairs in br-int."""

import logging

from ovsdbapp.backend.ovs_idl import connection
from ovsdbapp.schema.open_vswitch import impl_idl

from .. import constants as c

LOG = logging.getLogger(__name__)

ROOT_TABLE = 'Open_vSwitch'
EXTERNAL_IDS = 'external_ids'


class LocalOvs(object):
    def __init__(self, remote, timeout=30, api=None):
        """Connects to the local OVS DB unless an api (ovsdbapp
        Open_vSwitch backend) is given. timeout: of OVSDB commands, s."""
        self.remote = remote
        self.api = api if api is not None else self._connect(remote, timeout)

    @staticmethod
    def _connect(remote, timeout):
        idl = connection.OvsdbIdl.from_server(
            remote, c.OVS_SCHEMA, helper_tables=c.OVS_TABLES
        )
        return impl_idl.OvsdbIdl(connection.Connection(idl, timeout))

    def _external_ids(self):
        return self.api.db_get(ROOT_TABLE, '.', EXTERNAL_IDS).execute(
            check_error=True
        )

    def chassis_name(self):
        """external_ids:system-id of the Open_vSwitch row."""
        name = self._external_ids().get(c.OVS_EXT_ID_SYSTEM_ID)
        if not name:
            raise RuntimeError(
                'Open_vSwitch external_ids:%s is unset'
                % c.OVS_EXT_ID_SYSTEM_ID
            )
        return name

    def sb_remote(self):
        """external_ids:ovn-remote, None if unset."""
        return self._external_ids().get(c.OVS_EXT_ID_OVN_REMOTE) or None

    def integration_bridge(self):
        """external_ids:ovn-bridge or br-int."""
        return (
            self._external_ids().get(c.OVS_EXT_ID_OVN_BRIDGE)
            or c.DEFAULT_INTEGRATION_BRIDGE
        )

    def _iface_id(self, name):
        rows = self.api.db_find(
            'Interface', ('name', '=', name), columns=[EXTERNAL_IDS]
        ).execute(check_error=True)
        if not rows:
            return None
        return rows[0][EXTERNAL_IDS].get(c.OVS_EXT_ID_IFACE_ID, '')

    def ensure_port(self, bridge, name, iface_id):
        """Add port name to bridge with external_ids:iface-id; nothing is
        written when it is already there with that iface-id."""
        current = self._iface_id(name)
        if current == iface_id:
            return False
        LOG.info(
            'Adding OVS port %s (iface-id %s) to %s', name, iface_id, bridge
        )
        with self.api.transaction(check_error=True) as txn:
            txn.add(self.api.add_port(bridge, name, may_exist=True))
            txn.add(
                self.api.db_set(
                    'Interface',
                    name,
                    (EXTERNAL_IDS, {c.OVS_EXT_ID_IFACE_ID: iface_id}),
                )
            )
        return True

    def del_port(self, name):
        """Remove port name from whatever bridge has it, if it exists."""
        LOG.info('Removing OVS port %s', name)
        self.api.del_port(name, if_exists=True).execute(check_error=True)

    def list_ports(self, bridge, prefix=c.VETH_PREFIX):
        """Names of the ports of bridge starting with prefix."""
        names = self.api.list_ports(bridge).execute(check_error=True)
        return sorted(n for n in names if n.startswith(prefix))
