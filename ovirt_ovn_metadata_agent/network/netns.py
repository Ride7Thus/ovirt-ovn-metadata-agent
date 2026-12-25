"""Network namespaces of the metadata networks.

For a network: netns ovnmeta-<network_id> with a veth pair, the host end
ovm<id10>0 in br-int (external_ids:iface-id = the metadata port), the other
end ovm<id10>1 in the netns with the MAC of the metadata port, its MTU, and
the addresses 169.254.169.254/32 plus the metadata port's own cidrs.

Every step checks the current state first, so ensure() on a configured
network only reads. The host is reached through netlink.Netlink; every
function takes it as nl (default: the process-wide one).
"""

import ipaddress
import logging
import re

from .. import constants as c
from .. import utils
from . import netlink

LOG = logging.getLogger(__name__)

NS_PREFIX = c.NETNS_PREFIX
VETH_PREFIX = c.VETH_PREFIX
METADATA_ADDRESS = c.METADATA_ADDRESS
VETH_RE = re.compile(c.VETH_RE)


def _nl(nl):
    return nl if nl is not None else netlink.default()


def ns_name(network_id):
    return NS_PREFIX + network_id


def veth_names(network_id):
    veth_id = network_id.replace('-', '')[: c.VETH_ID_LENGTH]
    return VETH_PREFIX + veth_id + '0', VETH_PREFIX + veth_id + '1'


def list_namespaces(prefix=NS_PREFIX, nl=None):
    """Names of the namespaces starting with prefix."""
    return sorted(n for n in _nl(nl).namespaces() if n.startswith(prefix))


def network_namespaces(nl=None):
    """Network ids of the existing ovnmeta-* namespaces."""
    result = []
    for name in list_namespaces(nl=nl):
        network_id = name[len(NS_PREFIX) :]
        if utils.is_network_id(network_id):
            result.append(network_id)
    return result


def _normalize(cidr):
    return str(ipaddress.ip_interface(cidr))


def ensure(network_id, mac, cidrs, mtu, ovs, bridge, nl=None):
    """Create or fix the netns, veth pair, OVS port and addresses of a
    network. Idempotent. True if the netns itself had to be created: a
    process still running in a removed netns of the same name must be
    restarted."""
    nl = _nl(nl)
    ns = ns_name(network_id)
    host_veth, ns_veth = veth_names(network_id)
    mac = mac.lower()

    created = ns not in nl.namespaces()
    if created:
        LOG.info('Creating netns %s', ns)
        nl.add_netns(ns)

    host_links = nl.links()
    ns_links = nl.links(ns)
    if host_veth not in host_links:
        if ns_veth in host_links:
            nl.del_link(ns_veth)
        if ns_veth in ns_links:
            nl.del_link(ns_veth, ns)
        LOG.info('Creating veth pair %s/%s', host_veth, ns_veth)
        nl.add_veth(host_veth, ns_veth)
        host_links = nl.links()
        ns_links = nl.links(ns)
    if ns_veth not in ns_links:
        if ns_veth not in host_links:
            raise RuntimeError(
                'veth %s has no peer %s; remove it to recreate the pair'
                % (host_veth, ns_veth)
            )
        nl.move_link(ns_veth, ns)
        host_links = nl.links()
        ns_links = nl.links(ns)

    ovs.ensure_port(bridge, host_veth, iface_id=ns_name(network_id))

    host_link = host_links[host_veth]
    ns_link = ns_links[ns_veth]
    if not host_link.up:
        nl.set_link(host_veth, up=True)
    if ns_link.address != mac:
        nl.set_link(ns_veth, ns, address=mac)
    if mtu:
        if host_link.mtu != mtu:
            nl.set_link(host_veth, mtu=mtu)
        if ns_link.mtu != mtu:
            nl.set_link(ns_veth, ns, mtu=mtu)
    if not ns_link.up:
        nl.set_link(ns_veth, ns, up=True)

    desired = {_normalize(METADATA_ADDRESS)}
    desired.update(_normalize(cidr) for cidr in cidrs)
    current = {_normalize(a) for a in nl.addresses(ns_veth, ns)}
    for address in sorted(current - desired):
        LOG.info('Removing address %s from %s in %s', address, ns_veth, ns)
        nl.del_address(ns_veth, address, ns)
    for address in sorted(desired - current):
        LOG.info('Adding address %s to %s in %s', address, ns_veth, ns)
        nl.add_address(ns_veth, address, ns)

    lo = ns_links.get('lo')
    if lo is None or not lo.up:
        nl.set_link('lo', ns, up=True)
    return created


def remove(network_id, ovs, nl=None):
    """Remove the OVS port, the veth pair and the netns of a network."""
    nl = _nl(nl)
    ns = ns_name(network_id)
    host_veth, _ = veth_names(network_id)
    ovs.del_port(host_veth)
    if host_veth in nl.links():
        nl.del_link(host_veth)
    if ns in nl.namespaces():
        LOG.info('Removing netns %s', ns)
        nl.del_netns(ns)


def neighbor_mac(network_id, ip, nl=None):
    """The MAC of ip in the neighbor table of the netns, None if there is
    no usable entry (absent, FAILED or INCOMPLETE)."""
    _, ns_veth = veth_names(network_id)
    return _nl(nl).neighbor_mac(ns_veth, ip, ns_name(network_id))


def probe_neighbor(network_id, ip, nl=None, timeout=c.ARP_PROBE_TIMEOUT):
    """Make the netns resolve ip and wait up to timeout s for its MAC;
    the MAC or None. Failures are logged and give None."""
    nl = _nl(nl)
    ns = ns_name(network_id)
    try:
        nl.solicit(ip, ns)
        return netlink.wait_for(
            lambda: neighbor_mac(network_id, ip, nl), timeout
        )
    except (OSError, ValueError) as e:
        LOG.debug('Resolving %s in %s failed: %s', ip, ns, e)
        return None
