"""Network namespaces, links, addresses and neighbors through pyroute2
(netlink), instead of parsing the output of the ip command.

The only module that imports pyroute2: netns.py and the rest of the agent
use Netlink, and tests replace it with a fake. Works with pyroute2 0.6
(el8) and later.

A netlink socket keeps the namespace it was opened in. pyroute2 0.7+ opens
the socket of IPRoute(netns=...) inside that namespace itself (and opens it
lazily, so creating IPRoute in another namespace does not work there);
with 0.6 the socket is opened in a short-lived thread that enters the
namespace (setns(2) changes the namespace of the calling thread only), so
the other threads of the agent stay in the host namespace.

pyroute2 0.6 sends delete requests with NLM_F_CREATE|NLM_F_EXCL; kernels
5.19+ read NLM_F_EXCL as NLM_F_BULK and refuse them (EOPNOTSUPP), so a
refused delete is repeated with plain request flags.
"""

import collections
import contextlib
import ctypes
import ctypes.util
import errno
import ipaddress
import logging
import socket
import subprocess
import threading
import time

from pyroute2 import IPRoute
from pyroute2 import NetlinkError
from pyroute2 import netns as pr_netns
from pyroute2.netlink import NLM_F_ACK
from pyroute2.netlink import NLM_F_REQUEST
from pyroute2.netlink.rtnl import RTM_DELADDR
from pyroute2.netlink.rtnl import RTM_DELLINK

# IPRoute builds its methods (link, addr, ...) at run time.
# pylint: disable=no-member

LOG = logging.getLogger(__name__)

IFF_UP = 0x1
NUD_INCOMPLETE = 0x01
NUD_FAILED = 0x20
RT_SCOPE_LINK = 253
DISCARD_PORT = 9

Link = collections.namedtuple('Link', 'name index mtu address up')

_LIBC = []


def _libc():
    """libc for setns, loaded once in the parent: find_library() runs
    programs, which must not happen in a forked child."""
    if not _LIBC:
        _LIBC.append(
            ctypes.CDLL(ctypes.util.find_library('c'), use_errno=True)
        )
    return _LIBC[0]


def _enter(ns):
    """Move the calling thread into netns ns (never creates it)."""
    pr_netns.setns(ns, flags=0, libc=_libc())


def run_in_netns(ns, fn):
    """fn() in a thread inside netns ns; its result or exception."""
    result = {}

    def target():
        try:
            _enter(ns)
            result['value'] = fn()
        except BaseException as e:  # pylint: disable=broad-except
            result['error'] = e

    thread = threading.Thread(target=target, name='netns-' + ns[-8:])
    thread.start()
    thread.join()
    if 'error' in result:
        raise result['error']
    return result.get('value')


def open_iproute(ns=None, iproute=IPRoute):
    """IPRoute whose socket is in netns ns (the host namespace if None);
    never creates the namespace."""
    if ns is None:
        return iproute()
    try:
        return iproute(netns=ns, flags=0)
    except TypeError:
        # pyroute2 0.6: no netns argument; the socket is opened at once.
        return run_in_netns(ns, iproute)


def delete(request, msg_type, **kwargs):
    """request('del', **kwargs) of an IPRoute (link, addr); refused by
    EOPNOTSUPP (pyroute2 0.6 on kernels 5.19+), repeated as msg_type with
    plain request flags."""
    try:
        return request('del', **kwargs)
    except NetlinkError as e:
        if e.code != errno.EOPNOTSUPP:
            raise
    return request((msg_type, NLM_F_REQUEST | NLM_F_ACK), **kwargs)


class Netlink(object):
    """Host network state; ns=None is the host namespace."""

    @contextlib.contextmanager
    def _ipr(self, ns=None):
        ipr = open_iproute(ns)
        try:
            yield ipr
        finally:
            ipr.close()

    # Namespaces.

    def namespaces(self):
        return sorted(pr_netns.listnetns())

    def add_netns(self, ns):
        pr_netns.create(ns, libc=_libc())

    def del_netns(self, ns):
        pr_netns.remove(ns, libc=_libc())

    # Links.

    def links(self, ns=None):
        """{name: Link} of the namespace."""
        result = {}
        with self._ipr(ns) as ipr:
            for msg in ipr.get_links():
                name = msg.get_attr('IFLA_IFNAME')
                result[name] = Link(
                    name=name,
                    index=msg['index'],
                    mtu=msg.get_attr('IFLA_MTU'),
                    address=(msg.get_attr('IFLA_ADDRESS') or '').lower(),
                    up=bool(msg['flags'] & IFF_UP),
                )
        return result

    @staticmethod
    def _index(ipr, name):
        found = ipr.link_lookup(ifname=name)
        if not found:
            raise OSError(errno.ENODEV, 'no such link', name)
        return found[0]

    def add_veth(self, name, peer):
        with self._ipr() as ipr:
            ipr.link('add', ifname=name, kind='veth', peer=peer)

    def del_link(self, name, ns=None):
        with self._ipr(ns) as ipr:
            delete(ipr.link, RTM_DELLINK, index=self._index(ipr, name))

    def move_link(self, name, ns):
        """Move a link of the host namespace into ns."""
        with self._ipr() as ipr:
            ipr.link('set', index=self._index(ipr, name), net_ns_fd=ns)

    def set_link(self, name, ns=None, up=None, address=None, mtu=None):
        changes = {}
        if address is not None:
            changes['address'] = address
        if mtu is not None:
            changes['mtu'] = mtu
        if up is not None:
            changes['state'] = 'up' if up else 'down'
        with self._ipr(ns) as ipr:
            ipr.link('set', index=self._index(ipr, name), **changes)

    # Addresses.

    def addresses(self, name, ns=None):
        """Addresses of link name other than link-local, as normalized
        'ip/prefix' strings."""
        result = set()
        with self._ipr(ns) as ipr:
            for msg in ipr.get_addr(index=self._index(ipr, name)):
                if msg['scope'] == RT_SCOPE_LINK:
                    continue
                address = msg.get_attr('IFA_ADDRESS')
                result.add(
                    str(
                        ipaddress.ip_interface(
                            '%s/%d' % (address, msg['prefixlen'])
                        )
                    )
                )
        return result

    def global_addresses(self, name):
        """Global addresses (no prefix) of a host link; [] if it does not
        exist."""
        try:
            return sorted(
                cidr.split('/')[0]
                for cidr in self.addresses(name)
                if not ipaddress.ip_interface(cidr).ip.is_link_local
            )
        except OSError as e:
            LOG.warning('Can not read the addresses of %s: %s', name, e)
            return []

    def _addr(self, add, name, cidr, ns):
        interface = ipaddress.ip_interface(cidr)
        with self._ipr(ns) as ipr:
            kwargs = {
                'index': self._index(ipr, name),
                'address': str(interface.ip),
                'mask': interface.network.prefixlen,
            }
            if add:
                ipr.addr('add', **kwargs)
            else:
                delete(ipr.addr, RTM_DELADDR, **kwargs)

    def add_address(self, name, cidr, ns=None):
        self._addr(True, name, cidr, ns)

    def del_address(self, name, cidr, ns=None):
        self._addr(False, name, cidr, ns)

    # Neighbors.

    def neighbor_mac(self, name, ip, ns=None):
        """The MAC of ip in the neighbor table of link name, None if there
        is no usable entry (absent, FAILED or INCOMPLETE)."""
        ip = str(ipaddress.ip_address(ip))
        with self._ipr(ns) as ipr:
            index = self._index(ipr, name)
            for msg in ipr.get_neighbours(ifindex=index):
                if msg['ifindex'] != index:
                    continue
                if msg.get_attr('NDA_DST') != ip:
                    continue
                if msg['state'] & (NUD_FAILED | NUD_INCOMPLETE):
                    continue
                lladdr = msg.get_attr('NDA_LLADDR')
                if lladdr:
                    return lladdr.lower()
        return None

    def solicit(self, ip, ns=None):
        """Make the kernel resolve ip (ARP or neighbor solicitation) by
        sending an empty UDP datagram to its discard port."""
        address = ipaddress.ip_address(ip)
        family = socket.AF_INET if address.version == 4 else socket.AF_INET6

        def send():
            sock = socket.socket(family, socket.SOCK_DGRAM)
            try:
                sock.sendto(b'', (str(address), DISCARD_PORT))
            finally:
                sock.close()

        if ns is None:
            send()
        else:
            run_in_netns(ns, send)

    def listen(self, ns, port, backlog, keepalive):
        """A TCP socket listening on port of every IPv4 address of netns
        ns; it stays in ns whoever uses it. keepalive: (idle, interval,
        count); accepted connections inherit it. The caller closes the
        socket."""
        idle, interval, count = keepalive

        def make():
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                tcp = socket.IPPROTO_TCP
                sock.setsockopt(tcp, socket.TCP_KEEPIDLE, idle)
                sock.setsockopt(tcp, socket.TCP_KEEPINTVL, interval)
                sock.setsockopt(tcp, socket.TCP_KEEPCNT, count)
                sock.bind(('0.0.0.0', port))
                sock.listen(backlog)
            except BaseException:
                sock.close()
                raise
            return sock

        return run_in_netns(ns, make)

    # Processes.

    def spawn(self, ns, argv, timeout):
        """Run argv inside netns ns and wait for it (a daemon that forks
        returns at once). Raises OSError or subprocess errors; returns
        (returncode, stderr)."""
        libc = _libc()

        def enter():
            pr_netns.setns(ns, flags=0, libc=libc)

        proc = subprocess.run(
            argv,
            preexec_fn=enter,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stderr


def wait_for(predicate, timeout, interval=0.05, clock=time.monotonic):
    """predicate() until it returns a true value or timeout s pass; its
    last value."""
    deadline = clock() + timeout
    while True:
        value = predicate()
        if value or clock() >= deadline:
            return value
        time.sleep(interval)


_DEFAULT = []


def default():
    """The process-wide Netlink."""
    if not _DEFAULT:
        _DEFAULT.append(Netlink())
    return _DEFAULT[0]
