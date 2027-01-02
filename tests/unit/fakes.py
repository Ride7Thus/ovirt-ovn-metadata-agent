"""Test doubles: a stateful fake of netlink.Netlink, and config helpers."""

import errno
import os

from ovirt_ovn_metadata_agent import config
from ovirt_ovn_metadata_agent.network import netlink
from ovirt_ovn_metadata_agent.ovn import sb

NETWORK_ID = '6f1b3c2a-9d4e-4f5a-8b7c-1234567890ab'
NETWORK_ID2 = '0a1b2c3d-4e5f-4a6b-8c9d-0e1f2a3b4c5d'
MAC = '02:aa:bb:cc:dd:ee'


VENDOR_DIRS = {
    'static_dir': 'vendor-data.d',
    'package_static_dir': 'lib/vendor-data.d',
    'targets_dir': 'vendor-targets.d',
    'package_targets_dir': 'lib/vendor-targets.d',
}
EC2_PROVIDER_DIRS = {
    'ec2_providers_dir': 'ec2-meta.d',
    'package_ec2_providers_dir': 'lib/ec2-meta.d',
}


def make_config(tmpdir=None, **overrides):
    """Default Config; overrides are 'section.option' with underscores,
    e.g. default_provision_mode='all'. The vendor data directories are in
    tmpdir (missing unless a test creates them), never the host's."""
    cfg = config.load([])
    base = '/nonexistent-ovirt-ovn-metadata-agent'
    if tmpdir is not None:
        cfg.default.state_dir = str(tmpdir)
        base = str(tmpdir)
    for option, path in VENDOR_DIRS.items():
        setattr(cfg.vendordata, option, os.path.join(base, path))
    for option, path in EC2_PROVIDER_DIRS.items():
        setattr(cfg.metadata, option, os.path.join(base, path))
    for name, value in overrides.items():
        section, option = name.split('_', 1)
        setattr(getattr(cfg, section), option, value)
    return cfg


def metadata_port(network_id):
    return sb.MetadataPort(
        network_id=network_id,
        logical_port='ovnmeta-' + network_id,
        mac=MAC,
        cidrs=('10.0.0.2/24',),
        mtu=1442,
        datapath='dp-' + network_id,
    )


def service_port(network_id, tcp_port=9443):
    return sb.ServicePort(
        network_id=network_id,
        logical_port='ovnsvc-' + network_id,
        mac='02:00:00:00:00:03',
        cidrs=('10.0.0.3/24',),
        mtu=1442,
        datapath='dp-' + network_id,
        tcp_port=tcp_port,
    )


class FakeSocket(object):
    """The listening socket FakeNetlink.listen() returns."""

    def __init__(self, fd):
        self.fd = fd
        self.closed = False

    def fileno(self):
        return self.fd

    def close(self):
        self.closed = True


class FakeNetlink(object):
    """netlink.Netlink keeping host state in dicts.

    calls: every call as a tuple; changes(): the calls that change state.
    """

    READ_ONLY = (
        'namespaces',
        'links',
        'addresses',
        'global_addresses',
        'neighbor_mac',
    )

    def __init__(self):
        self.netns = set()
        self.link_table = {None: {'lo': self._new('lo', up=True)}}
        self.address_table = {}
        self.neighbors = {}
        self.solicited = []
        self.spawned = []
        self.spawn_result = (0, '')
        self.sockets = []
        self.calls = []
        self._index = 1

    def _new(self, name, up=False, mtu=1500, address='aa:aa:aa:aa:aa:aa'):
        self._index = getattr(self, '_index', 0) + 1
        return {'mtu': mtu, 'address': address, 'up': up, 'index': self._index}

    def changes(self):
        return [c for c in self.calls if c[0] not in self.READ_ONLY]

    def _ns(self, ns):
        if ns is not None and ns not in self.netns:
            raise OSError(errno.ENOENT, 'no such netns', ns)
        return self.link_table[ns]

    def _link(self, name, ns):
        links = self._ns(ns)
        if name not in links:
            raise OSError(errno.ENODEV, 'no such link', name)
        return links[name]

    def namespaces(self):
        self.calls.append(('namespaces',))
        return sorted(self.netns)

    def add_netns(self, ns):
        self.calls.append(('add_netns', ns))
        self.netns.add(ns)
        self.link_table[ns] = {'lo': self._new('lo')}

    def del_netns(self, ns):
        self.calls.append(('del_netns', ns))
        self.netns.discard(ns)
        self.link_table.pop(ns, None)

    def links(self, ns=None):
        self.calls.append(('links', ns))
        return {
            name: netlink.Link(
                name, link['index'], link['mtu'], link['address'], link['up']
            )
            for name, link in self._ns(ns).items()
        }

    def add_veth(self, name, peer):
        self.calls.append(('add_veth', name, peer))
        self.link_table[None][name] = self._new(name)
        self.link_table[None][peer] = self._new(peer)

    def del_link(self, name, ns=None):
        self.calls.append(('del_link', name, ns))
        self._link(name, ns)
        del self.link_table[ns][name]

    def move_link(self, name, ns):
        self.calls.append(('move_link', name, ns))
        link = self._link(name, None)
        del self.link_table[None][name]
        self._ns(ns)[name] = link

    def set_link(self, name, ns=None, up=None, address=None, mtu=None):
        call = ('set_link', name, ns)
        link = self._link(name, ns)
        if up is not None:
            link['up'] = up
            call += ('up',) if up else ('down',)
        if address is not None:
            link['address'] = address
            call += ('address', address)
        if mtu is not None:
            link['mtu'] = mtu
            call += ('mtu', mtu)
        self.calls.append(call)

    def addresses(self, name, ns=None):
        self.calls.append(('addresses', name, ns))
        self._link(name, ns)
        return set(self.address_table.get((ns, name), set()))

    def global_addresses(self, name):
        self.calls.append(('global_addresses', name))
        return sorted(
            a.split('/')[0] for a in self.address_table.get((None, name), ())
        )

    def add_address(self, name, cidr, ns=None):
        self.calls.append(('add_address', name, cidr, ns))
        self._link(name, ns)
        self.address_table.setdefault((ns, name), set()).add(cidr)

    def del_address(self, name, cidr, ns=None):
        self.calls.append(('del_address', name, cidr, ns))
        self.address_table[(ns, name)].discard(cidr)

    def neighbor_mac(self, name, ip, ns=None):
        self.calls.append(('neighbor_mac', name, ip, ns))
        return self.neighbors.get((ns, name, ip))

    def solicit(self, ip, ns=None):
        self.calls.append(('solicit', ip, ns))
        self.solicited.append((ns, ip))

    def listen(self, ns, port, backlog, keepalive):
        self.calls.append(('listen', ns, port, keepalive))
        self._ns(ns)
        self.sockets.append(FakeSocket(40 + len(self.sockets)))
        return self.sockets[-1]

    def spawn(self, ns, argv, timeout):
        self.calls.append(('spawn', ns, tuple(argv)))
        self._ns(ns)
        self.spawned.append((ns, list(argv)))
        return self.spawn_result
