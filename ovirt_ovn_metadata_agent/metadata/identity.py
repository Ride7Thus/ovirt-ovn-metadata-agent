"""Which VM port sent a request.

The provider gives VM ports dynamic addresses, so SB has their MAC but not
their IP. The netns of the network resolved the client IP through ARP to
answer the TCP handshake, so its neighbor table maps the IP to the MAC; the
MAC leads to the Port_Binding, which must be a VM port bound to this
chassis.
"""

import collections
import ipaddress
import logging

from ..network import netns as netns_mod

LOG = logging.getLogger(__name__)

Identity = collections.namedtuple(
    'Identity', 'network_id ip mac logical_port vnic_id port_security'
)
Identity.__new__.__defaults__ = (False,)


class IdentityResolver(object):
    def __init__(self, sb, chassis_name, netns=netns_mod):
        self.sb = sb
        self.chassis_name = chassis_name
        self.netns = netns

    def resolve(self, network_id, ip):
        """Identity of the client ip in the network, None if there is none.

        1. mac = netns.neighbor_mac(network_id, ip); if None,
           netns.probe_neighbor() resolves it.
        2. ports = sb.find_vif_by_mac(network_id, mac).
        3. Keep the ports bound to the local chassis.
        4. Exactly one -> Identity, else None; the reason (no MAC, no port,
           not local, more than one port) is logged.
        """
        try:
            ip = str(ipaddress.ip_address(ip))
        except ValueError:
            LOG.warning('Network %s: invalid client IP %r', network_id, ip)
            return None

        mac = self.netns.neighbor_mac(network_id, ip)
        if mac is None:
            mac = self.netns.probe_neighbor(network_id, ip)
        if mac is None:
            LOG.warning('Network %s: no MAC for %s', network_id, ip)
            return None

        ports = self.sb.find_vif_by_mac(network_id, mac)
        if not ports:
            LOG.warning(
                'Network %s: no VM port with MAC %s (IP %s)',
                network_id,
                mac,
                ip,
            )
            return None
        local = [p for p in ports if p.chassis == self.chassis_name]
        if not local:
            LOG.warning(
                'Network %s: port %s with MAC %s (IP %s) is not bound to '
                'this chassis (%s)',
                network_id,
                ', '.join(p.logical_port for p in ports),
                mac,
                ip,
                ', '.join(sorted(set(str(p.chassis) for p in ports))),
            )
            return None
        if len(local) > 1:
            LOG.error(
                'Network %s: %d ports with MAC %s on this chassis: %s',
                network_id,
                len(local),
                mac,
                ', '.join(p.logical_port for p in local),
            )
            return None
        port = local[0]
        return Identity(
            network_id=network_id,
            ip=ip,
            mac=mac,
            logical_port=port.logical_port,
            vnic_id=port.vnic_id,
            port_security=port.port_security,
        )
