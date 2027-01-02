"""End-to-end check of the service proxy with real OVS, OVN and haproxy.

Same environment as test_e2e.py (root, OVN_FUNCTIONAL=1, run.sh). The
service proxy port is created in NB the way ovirt-provider-ovn does it. The
"VM" is a netns with a veth in br-int; the target is an echo server on an
address of the host that the VM has no way to but the service proxy.

SERVICE_IDLE_WAIT: seconds the idle connection is left alone (default 10).
"""

import os
import re
import shutil
import signal
import socket
import socketserver
import tempfile
import threading
import time

import pytest

from ovirt_ovn_metadata_agent.network import netlink

from . import test_e2e as e2e
from .test_e2e import nbctl
from .test_e2e import sh
from .test_e2e import vsctl
from .test_e2e import wait_for

pytestmark = e2e.pytestmark

IDLE_WAIT = int(os.environ.get('SERVICE_IDLE_WAIT', '10'))
SWITCH = 'func-svc-net'
VM_PORT = 'func-vm2'
VM_MAC = '56:6f:00:00:00:02'
VM_IP = '10.1.0.10'
VM_NS = 'func-vm2'
VM_HOST_VETH = 'func-vm2-h'
VM_NS_VETH = 'func-vm2-g'
META_IP = '10.1.0.2'
SERVICE_IP = '10.1.0.3'
SERVICE_PORT = 9443
NEW_SERVICE_PORT = 8443
TARGET_IP = '192.0.2.10'
TARGET_PORT = 19443
OTHER_PORT = 19444
MAX_PER_SOURCE = 4
GRACE = 5
RESYNC = 3


class Echo(socketserver.BaseRequestHandler):
    def handle(self):
        while True:
            data = self.request.recv(4096)
            if not data:
                return
            self.request.sendall(data)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def serve(port):
    server = Server((TARGET_IP, port), Echo)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture(scope='module')
def target():
    """Echo servers on the target's address: the target and another port
    that the VM must not reach."""
    sh('ip', 'addr', 'replace', TARGET_IP + '/32', 'dev', 'lo')
    sh('ip', 'link', 'set', 'lo', 'up')
    servers = [serve(port) for port in (TARGET_PORT, OTHER_PORT)]
    yield
    for server in servers:
        server.shutdown()
        server.server_close()
    sh('ip', 'addr', 'del', TARGET_IP + '/32', 'dev', 'lo')


def add_localport(name, mac, ip, *external_ids):
    nbctl(
        *['lsp-add', SWITCH, name],
        *['--', 'lsp-set-type', name, 'localport'],
        *['--', 'lsp-set-addresses', name, '%s %s' % (mac, ip)],
        *['--', 'set', 'Logical_Switch_Port', name],
        *['external_ids:' + item for item in external_ids]
    )


@pytest.fixture(scope='module')
def network():
    """A network with a service proxy port only."""
    nbctl('--if-exists', 'ls-del', SWITCH)
    nbctl('ls-add', SWITCH)
    network_id = nbctl(
        '--bare', '--columns=_uuid', 'find', 'Logical_Switch', 'name=' + SWITCH
    )
    add_localport(
        'ovnsvc-' + network_id,
        '02:00:00:00:01:03',
        SERVICE_IP,
        'ovirt_device_owner="ovirt:service-proxy"',
        'ovirt_network_id=' + network_id,
        'ovirt_service_proxy_cidrs="%s/24"' % SERVICE_IP,
        'ovirt_service_proxy_port="%d"' % SERVICE_PORT,
        'ovirt_mtu="1442"',
    )
    nbctl(
        *['lsp-add', SWITCH, VM_PORT],
        *['--', 'lsp-set-addresses', VM_PORT, '%s %s' % (VM_MAC, VM_IP)]
    )
    yield network_id
    nbctl('--if-exists', 'ls-del', SWITCH)


@pytest.fixture(scope='module')
def vm(network):
    sh('ip', 'netns', 'del', VM_NS, check=False)
    vsctl('--if-exists', 'del-port', VM_HOST_VETH)
    sh('ip', 'netns', 'add', VM_NS)
    peer = ['type', 'veth', 'peer', 'name', VM_NS_VETH]
    sh('ip', 'link', 'add', VM_HOST_VETH, *peer)
    sh('ip', 'link', 'set', VM_NS_VETH, 'netns', VM_NS)
    vsctl(
        *['add-port', 'br-int', VM_HOST_VETH],
        *['--', 'set', 'Interface', VM_HOST_VETH],
        'external_ids:iface-id=' + VM_PORT
    )
    sh('ip', 'link', 'set', VM_HOST_VETH, 'up')
    for args in (
        ['link', 'set', VM_NS_VETH, 'address', VM_MAC],
        ['link', 'set', VM_NS_VETH, 'mtu', '1442'],
        ['link', 'set', VM_NS_VETH, 'up'],
        ['addr', 'add', VM_IP + '/24', 'dev', VM_NS_VETH],
        # A hostile VM: everything goes to the service proxy port.
        ['route', 'add', 'default', 'via', SERVICE_IP],
    ):
        sh('ip', '-n', VM_NS, *args)
    e2e.disable_tx_offload(VM_NS, VM_NS_VETH)
    wait_for(
        lambda: e2e.chassis_bound(VM_PORT), what='VM port bound to the chassis'
    )
    yield network
    vsctl('--if-exists', 'del-port', VM_HOST_VETH)
    sh('ip', 'netns', 'del', VM_NS, check=False)


@pytest.fixture(scope='module')
def agent(vm, target):
    workdir = tempfile.mkdtemp(prefix='ovn-svc-func-', dir='/var/tmp')
    os.chmod(workdir, 0o755)
    state = os.path.join(workdir, 'state')
    conf = os.path.join(workdir, 'agent.conf')
    with open(conf, 'w') as f:
        f.write(
            '[DEFAULT]\nstate-dir=%s\nteardown-grace=%d\n'
            'resync-interval=%d\nlog-level=DEBUG\n'
            '[ENGINE]\nurl=https://engine.invalid/ovirt-engine\n'
            'password-file=/nonexistent\ndatacenter=FuncDC\n'
            'timeout=2\nretries=0\n'
            '[SERVICE_PROXY]\ntarget=%s:%d\nmax-connections-per-source=%d\n'
            'keepalive-idle=2\nkeepalive-interval=1\nkeepalive-count=2\n'
            % (state, GRACE, RESYNC, TARGET_IP, TARGET_PORT, MAX_PER_SOURCE)
        )
    instance = e2e.Agent(conf, os.path.join(workdir, 'agent.log'))
    instance.start()
    yield instance, state
    instance.stop()
    instance.command('cleanup')
    print(instance.log())
    shutil.rmtree(workdir, ignore_errors=True)


def proxy_pid(state, network_id):
    return e2e.haproxy_pid(state, 'ovnsvc-' + network_id)


def alive(pid):
    """False for a zombie too: nobody reaps them in the container."""
    try:
        with open('/proc/%d/cmdline' % pid) as f:
            return bool(f.read())
    except FileNotFoundError:
        return False


def ready(agent, network_id):
    _, state = agent
    ns = 'ovnsvc-' + network_id

    def check():
        return ns in e2e.namespaces() and proxy_pid(state, network_id)

    pid = wait_for(check, timeout=60, what='netns and service proxy')
    veth = 'ovp%s1' % network_id.replace('-', '')[:10]
    e2e.disable_tx_offload(ns, veth)
    return pid


def connect(port=SERVICE_PORT, ip=SERVICE_IP):
    """A TCP connection from the VM."""

    def make():
        return socket.create_connection((ip, port), timeout=3)

    return netlink.run_in_netns(VM_NS, make)


def echo(sock, data=b'ping'):
    """True if the target answers through sock."""
    try:
        sock.sendall(data)
        return sock.recv(len(data)) == data
    except OSError:
        return False


def proxied(port=SERVICE_PORT):
    try:
        with connect(port) as sock:
            return echo(sock)
    except OSError:
        return False


def connections(network_id):
    """Established connections in the namespace, with their timers."""
    ns = 'ovnsvc-' + network_id
    out = sh('ip', 'netns', 'exec', ns, 'ss', '-Htno', 'state', 'established')
    return out.splitlines()


@pytest.fixture
def network_id(agent, vm):
    """The network with a ready service proxy and no connections."""
    ready(agent, vm)
    wait_for(proxied, what='the service proxy')
    wait_for(lambda: not connections(vm), what='no connections')
    return vm


def test_only_the_service_proxy_is_provisioned(agent, network_id):
    _, state = agent
    assert 'ovnmeta-' + network_id not in e2e.namespaces()
    assert e2e.haproxy_pid(state, network_id) is None
    host_veth = 'ovp%s0' % network_id.replace('-', '')[:10]
    assert host_veth in vsctl('list-ports', 'br-int').split()
    iface_id = vsctl('get', 'Interface', host_veth, 'external_ids:iface-id')
    assert iface_id.strip('"') == 'ovnsvc-' + network_id


def test_large_transfer(network_id):
    data = os.urandom(1024 * 1024)
    with connect() as sock:
        sender = threading.Thread(target=sock.sendall, args=(data,))
        sender.start()
        received = b''
        while len(received) < len(data):
            chunk = sock.recv(65536)
            assert chunk
            received += chunk
        sender.join()
    assert received == data


@pytest.mark.parametrize(
    'ip, port',
    [
        (SERVICE_IP, TARGET_PORT),
        (SERVICE_IP, OTHER_PORT),
        (SERVICE_IP, 80),
        (TARGET_IP, TARGET_PORT),
        (TARGET_IP, OTHER_PORT),
    ],
)
def test_nothing_else_is_reachable(network_id, ip, port):
    with pytest.raises(OSError):
        connect(port, ip)


def test_connections_per_source_are_limited(network_id):
    socks = [connect() for _ in range(MAX_PER_SOURCE)]
    try:
        assert all(echo(sock) for sock in socks)
        with connect() as extra:
            assert not echo(extra)
        assert all(echo(sock) for sock in socks)
        socks.pop().close()
        wait_for(proxied, what='a free connection slot')
    finally:
        for sock in socks:
            sock.close()


def test_idle_connection_survives_agent_restart(agent, network_id):
    instance, state = agent
    pid = proxy_pid(state, network_id)
    with connect() as sock:
        assert echo(sock)
        instance.stop()
        assert echo(sock)
        instance.start()
        time.sleep(max(IDLE_WAIT, RESYNC * 2))
        assert echo(sock)
    assert proxy_pid(state, network_id) == pid


def test_vanished_vm_is_dropped(network_id):
    """Keepalive frees the connections of a VM that is gone without FIN,
    as after a migration; a live idle VM keeps them."""
    with connect() as sock:
        assert echo(sock)
        time.sleep(6)
        assert len(connections(network_id)) == 1
        assert 'timer:(keepalive' in connections(network_id)[0]
        sh('ip', '-n', VM_NS, 'link', 'set', VM_NS_VETH, 'down')
        try:
            wait_for(
                lambda: not connections(network_id),
                timeout=20,
                what='the dead connection to be dropped',
            )
        finally:
            sh('ip', '-n', VM_NS, 'link', 'set', VM_NS_VETH, 'up')
            route = ['route', 'replace', 'default', 'via', SERVICE_IP]
            sh('ip', '-n', VM_NS, *route)


def test_restarted_after_kill(agent, network_id):
    _, state = agent
    pid = proxy_pid(state, network_id)
    os.kill(pid, signal.SIGKILL)

    def restarted():
        new_pid = proxy_pid(state, network_id)
        return new_pid and new_pid != pid

    wait_for(restarted, timeout=RESYNC * 4 + 10, what='restart')
    wait_for(proxied, what='the service proxy after a restart')


def test_status(agent, network_id):
    instance, _ = agent
    out = instance.command('status').stdout
    address = '%s:%d' % (TARGET_IP, TARGET_PORT)
    assert 'service proxy: target %s reachable' % address in out
    note = 'port %d to %s' % (SERVICE_PORT, address)
    assert re.search(r'%s +yes +\d+ +yes +%s' % (network_id, note), out)


def test_metadata_comes_and_goes_beside_it(agent, network_id):
    _, state = agent
    pid = proxy_pid(state, network_id)
    meta_port = 'ovnmeta-' + network_id
    with connect() as sock:
        assert echo(sock)
        add_localport(
            meta_port,
            e2e.metadata_mac(network_id),
            META_IP,
            'ovirt_network_id=' + network_id,
            'ovirt_metadata_cidrs="%s/24"' % META_IP,
        )
        e2e.ready(agent, network_id)
        assert echo(sock)
        nbctl('lsp-del', meta_port)
        wait_for(
            lambda: meta_port not in e2e.namespaces(),
            what='the metadata netns to be removed',
        )
        assert echo(sock)
    assert proxy_pid(state, network_id) == pid


def test_tcp_port_change(agent, network_id):
    """As after a change of ovn-service-proxy-port of the provider."""
    port = 'ovnsvc-' + network_id
    key = 'external_ids:ovirt_service_proxy_port'
    column = ['set', 'Logical_Switch_Port', port]
    nbctl(*column, '%s="%d"' % (key, NEW_SERVICE_PORT))
    wait_for(lambda: proxied(NEW_SERVICE_PORT), what='the new TCP port')
    assert not proxied(SERVICE_PORT)
    nbctl(*column, '%s="%d"' % (key, SERVICE_PORT))
    wait_for(proxied, what='the old TCP port')


def test_cleanup_and_recreation(agent, network_id):
    instance, state = agent
    instance.stop()
    result = instance.command('cleanup')
    assert result.returncode == 0, result.stdout
    assert 'ovnsvc-' not in e2e.namespaces()
    assert 'ovp' not in vsctl('list-ports', 'br-int')
    assert not [name for name in os.listdir(state) if 'ovnsvc-' in name]
    instance.start()
    ready(agent, network_id)
    wait_for(proxied, what='the service proxy after cleanup')


def test_removed_with_the_network(agent, network_id):
    _, state = agent
    pid = proxy_pid(state, network_id)
    nbctl('ls-del', SWITCH)
    wait_for(
        lambda: 'ovnsvc-' + network_id not in e2e.namespaces(),
        what='the netns to be removed',
    )
    assert 'ovp' not in vsctl('list-ports', 'br-int')
    assert not alive(pid)
    assert not [name for name in os.listdir(state) if 'ovnsvc-' in name]
