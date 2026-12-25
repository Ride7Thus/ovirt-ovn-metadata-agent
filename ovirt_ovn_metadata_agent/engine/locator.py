"""Where things are in the engine: the data center of this host and the VM
owning a vNIC.

A MAC address is unique within a data center, so the VM of a port is found
by searching the VMs of the host's data center by MAC. The answer never
changes for a vNIC and is kept until the VM leaves this host.
"""

import logging
import re
import socket
import threading

from ..network import netlink
from . import ref_id
from .cache import PermanentMap

LOG = logging.getLogger(__name__)

_PLAIN_SEARCH_VALUE = re.compile(r'^[A-Za-z0-9_.:-]+$')


class LocatorError(Exception):
    pass


def search_value(value):
    """value for an engine search expression, quoted unless plain."""
    if _PLAIN_SEARCH_VALUE.match(value):
        return value
    return '"%s"' % value.replace('"', '\\"')


class Locator(object):
    def __init__(
        self,
        client,
        datacenter=None,
        mgmt_interface='ovirtmgmt',
        nl=None,
        fqdn=socket.getfqdn,
    ):
        """client: engine.client.EngineClient."""
        self.client = client
        self._datacenter = datacenter
        self.mgmt_interface = mgmt_interface
        self._nl = nl
        self._fqdn = fqdn
        self._vm_of_vnic = PermanentMap()
        self._seeded = PermanentMap()
        self._lock = threading.Lock()

    def candidates(self):
        """Names the engine may know this host by: FQDN, then the
        addresses of the management interface."""
        result = []
        fqdn = self._fqdn()
        if fqdn:
            result.append(fqdn)
        nl = self._nl if self._nl is not None else netlink.default()
        for address in nl.global_addresses(self.mgmt_interface):
            if address not in result:
                result.append(address)
        return result

    def datacenter(self):
        """The name of this host's data center: [ENGINE] datacenter, or
        detected once. For each of candidates(), a host search by address;
        the first host found gives its cluster, the cluster its data
        center. Raises LocatorError if no candidate is found."""
        with self._lock:
            if self._datacenter is None:
                self._datacenter = self._detect_datacenter()
            return self._datacenter

    def _detect_datacenter(self):
        candidates = self.candidates()
        for candidate in candidates:
            hosts = self.client.search_hosts(
                'address=%s' % search_value(candidate)
            )
            if not hosts:
                continue
            host = hosts[0]
            cluster = self.client.cluster(ref_id(host.cluster))
            dc = self.client.datacenter(ref_id(cluster.data_center))
            LOG.info(
                'This host is %s (%s) in data center %s',
                host.name,
                candidate,
                dc.name,
            )
            return dc.name
        raise LocatorError(
            'This host is not found in the engine by any of %s; set '
            '[ENGINE] datacenter or [ENGINE] mgmt-interface'
            % ', '.join(candidates)
        )

    def seed(self, vm_id, macs):
        """Remember that the VM starting here has these MACs (from the
        hook); used before searching the engine."""
        for mac in macs:
            self._seeded.set(mac.lower(), vm_id)

    def forget_vm(self, vm_id):
        """Drop what is known about the VM (it left this host)."""
        self._vm_of_vnic.discard_value(vm_id)
        self._seeded.discard_value(vm_id)

    def vm_id_by_mac(self, mac, vnic_id):
        """The id of the VM with this vNIC: remembered by vnic_id, else
        seeded by the hook, else a VM search "Vnic.mac=<mac> and
        datacenter=<dc>". Exactly one VM -> its id; else None (logged)."""
        mac = mac.lower()
        if vnic_id:
            vm_id = self._vm_of_vnic.get(vnic_id)
            if vm_id is not None:
                return vm_id
        vm_id = self._seeded.get(mac)
        if vm_id is None:
            vm_id = self._search(mac)
        if vm_id is not None and vnic_id:
            self._vm_of_vnic.set(vnic_id, vm_id)
        return vm_id

    def _search(self, mac):
        query = 'Vnic.mac=%s and datacenter=%s' % (
            mac,
            search_value(self.datacenter()),
        )
        vms = self.client.search_vms(query)
        if len(vms) == 1:
            return vms[0].id
        if not vms:
            LOG.warning('No VM with MAC %s in the engine', mac)
        else:
            LOG.error(
                '%d VMs with MAC %s in data center %s: %s',
                len(vms),
                mac,
                self.datacenter(),
                ', '.join(v.name or v.id for v in vms),
            )
        return None
