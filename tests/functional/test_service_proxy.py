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
import ssl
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
SNI_PORTS = {'one.service.test': 19445, 'two.service.test': 19446}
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


class TLSEcho(Echo):
    def handle(self):
        try:
            self.request = self.server.context.wrap_socket(
                self.request, server_side=True
            )
            super().handle()
        except OSError:
            pass


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    context = None


def serve(port, handler=Echo):
    server = Server((TARGET_IP, port), handler)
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


@pytest.fixture(scope='module')
def tls_services(target):
    """TLS echo servers, each with its own certificate; the sni-targets
    line for them and {name: certificate file}."""
    workdir = tempfile.mkdtemp(prefix='ovn-svc-tls-', dir='/var/tmp')
    items, certs, servers = [], {}, []
    for name, port in SNI_PORTS.items():
        cert, key = (os.path.join(workdir, name + x) for x in ('.crt', '.key'))
        sh(
            *['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes'],
            *['-subj', '/CN=' + name, '-addext', 'subjectAltName=DNS:' + name],
            *['-days', '2', '-keyout', key, '-out', cert]
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        servers.append(serve(port, TLSEcho))
        servers[-1].context = context
        certs[name] = cert
        items.append('%s@%s:%d' % (name, TARGET_IP, port))
    yield 'sni-targets=%s\n' % ', '.join(items), certs
    for server in servers:
        server.shutdown()
        server.server_close()
    shutil.rmtree(workdir, ignore_errors=True)


def read_conf(agent):
    with open(agent[0].conf) as f:
        return f.read()


def reconfigure(agent, network_id, text):
    """Restart the agent with another configuration, which has to restart
    haproxy."""
    instance, state = agent
    pid = ready(agent, network_id)
    instance.stop()
    with open(instance.conf, 'w') as f:
        f.write(text)
    instance.start()
    wait_for(
        lambda: proxy_pid(state, network_id) not in (None, pid),
        timeout=60,
        what='a new haproxy',
    )


@pytest.fixture
def sni_only(agent, vm, tls_services):
    """sni-targets without a target; {name: certificate file}."""
    line, certs = tls_services
    before = read_conf(agent)
    without_target = re.sub('(?m)^target=.*\n', '', before)
    assert without_target != before
    reconfigure(agent, vm, without_target + line)
    yield certs
    reconfigure(agent, vm, before)


@pytest.fixture(scope='module')
def sni(agent, vm, tls_services):
    """sni-targets beside the target, for the rest of the tests;
    {name: certificate file}."""
    line, certs = tls_services
    reconfigure(agent, vm, read_conf(agent) + line)
    return certs


class TLSClient(object):
    """TLS over sock that lets the test cut the ClientHello into pieces."""

    def __init__(self, sock, name, cafile=None, large=False):
        self.sock = sock
        context = ssl.create_default_context(cafile=cafile)
        if large:
            # As with the key shares of post-quantum key exchange, or worse.
            context.set_alpn_protocols(['%0250d' % i for i in range(32)])
        self.incoming = ssl.MemoryBIO()
        self.outgoing = ssl.MemoryBIO()
        self.tls = context.wrap_bio(
            self.incoming, self.outgoing, server_hostname=name
        )
        try:
            self.tls.do_handshake()
        except ssl.SSLWantReadError:
            pass
        self.hello = self.outgoing.read()

    def _run(self, action):
        while True:
            try:
                result = action()
            except ssl.SSLWantReadError:
                result = None
            self.sock.sendall(self.outgoing.read())
            if result is not None:
                return result
            data = self.sock.recv(65536)
            assert data, 'connection closed'
            self.incoming.write(data)

    def connect(self, pieces=1):
        """The handshake; it checks the certificate and its name."""
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        size = len(self.hello) // pieces + 1
        for start in range(0, len(self.hello), size):
            if start:
                time.sleep(0.2)
            self.sock.sendall(self.hello[start : start + size])
        self._run(lambda: self.tls.do_handshake() or True)

    def echo(self, data=b'ping'):
        self.tls.write(data)
        received = b''
        while len(received) < len(data):
            received += self._run(lambda: self.tls.read(65536))
        return received == data


def client_hello_without_sni():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    outgoing = ssl.MemoryBIO()
    try:
        context.wrap_bio(ssl.MemoryBIO(), outgoing).do_handshake()
    except ssl.SSLWantReadError:
        pass
    return outgoing.read()


def closed(sock):
    """True if the other end closes sock without an answer."""
    sock.settimeout(3)
    try:
        return sock.recv(1) == b''
    except ConnectionResetError:
        return True


def test_sni_without_target(sni_only):
    for name, cert in sni_only.items():
        with connect() as sock:
            client = TLSClient(sock, name, cert)
            client.connect(pieces=3)
            assert client.echo()
    with connect() as sock:
        sock.sendall(TLSClient(sock, 'other.test').hello)
        assert closed(sock)
    for data in (client_hello_without_sni(), b'ping'):
        with connect() as sock:
            sock.sendall(data)
            assert closed(sock)


@pytest.mark.parametrize('name', sorted(SNI_PORTS))
@pytest.mark.parametrize(
    'large, pieces', [(False, 1), (False, 5), (True, 1), (True, 5)]
)
def test_sni_selects_the_service(sni, name, large, pieces):
    with connect() as sock:
        client = TLSClient(sock, name, sni[name], large)
        assert len(client.hello) > (8000 if large else 100)
        client.connect(pieces)
        assert client.echo()
        assert client.echo(os.urandom(200000))


def test_sni_ignores_case(sni):
    name = sorted(sni)[0]
    with connect() as sock:
        client = TLSClient(sock, name, sni[name])
        assert client.hello.count(name.encode()) == 1
        # The server takes any name; the client then fails on the changed
        # ClientHello, but only after an answer that is not an echo.
        hello = client.hello.replace(name.encode(), name.upper().encode())
        sock.sendall(hello)
        answer = sock.recv(len(hello))
        assert answer and not hello.startswith(answer)


@pytest.mark.parametrize('name', ['other.test', 'x.' + min(SNI_PORTS), None])
def test_other_names_go_to_the_target(sni, name):
    # The target is a plain echo server.
    with connect() as sock:
        hello = (
            TLSClient(sock, name).hello if name else client_hello_without_sni()
        )
        assert echo(sock, hello)


def test_no_tls_goes_to_the_target(sni):
    start = time.time()
    assert proxied()
    assert time.time() - start < 3


def test_silent_client_waits_for_the_target(sni):
    with connect() as sock:
        time.sleep(6)
        assert echo(sock)


def test_sni_status(agent, vm, sni):
    instance, _ = agent
    out = instance.command('status').stdout
    assert 'target %s:%d reachable' % (TARGET_IP, TARGET_PORT) in out
    for name, port in SNI_PORTS.items():
        assert 'SNI %s %s:%d reachable' % (name, TARGET_IP, port) in out
        assert '%s@%s:%d' % (name, TARGET_IP, port) in out


def test_sni_connection_survives_agent_restart(agent, vm, sni):
    instance, state = agent
    pid = proxy_pid(state, vm)
    name = min(sni)
    with connect() as sock:
        client = TLSClient(sock, name, sni[name])
        client.connect()
        instance.stop()
        instance.start()
        time.sleep(RESYNC * 2)
        assert client.echo()
    assert proxy_pid(state, vm) == pid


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
