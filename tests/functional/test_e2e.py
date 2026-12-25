"""End-to-end check on one host with real OVS, OVN and haproxy: the
network namespaces and haproxy (phase 2), the VM data path from the vdsm
hook to the metadata API (phase 3), IMDSv2 tokens and static vendor_data
(phase 4).

Needs root, a running OVN (NB, SB, northd), OVS and ovn-controller on this
host; tests/functional/run.sh provides them in a container. Skipped unless
OVN_FUNCTIONAL=1.

A network with a metadata port is created in NB the way ovirt-provider-ovn
does it; a "VM" is a netns with a veth in br-int bound to a VM port with a
dynamic address. The agent runs as a subprocess with short timers.
"""

import email
import hashlib
import http.server
import json
import os
import shutil
import signal
import socketserver
import subprocess
import sys
import tempfile
import threading
import time

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get('OVN_FUNCTIONAL') != '1' or os.geteuid() != 0,
    reason='set OVN_FUNCTIONAL=1 and run as root with OVS and OVN',
)

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
CHASSIS = os.environ.get('OVN_CHASSIS', 'chassis-1')
NEIGH_WAIT = int(os.environ.get('OVN_NEIGH_WAIT', '60'))
SWITCH = 'func-meta-net'
VM_PORT = 'func-vm1'
VM_MAC = '56:6f:00:00:00:01'
VM_NS = 'func-vm1'
VM_HOST_VETH = 'func-vm1-h'
VM_NS_VETH = 'func-vm1-g'
VNIC_ID = 'vnic-func-1'
META_IP = '10.0.0.2'
GRACE = 5
RESYNC = 3
VENDOR_DATA = {'cloud-init': '#cloud-config\nruncmd:\n  - [true]\n'}


def sh(*cmd, check=True):
    result = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
        check=False,
    )
    if check and result.returncode != 0:
        raise AssertionError(
            '%s failed: %s' % (' '.join(cmd), result.stderr.strip())
        )
    return result.stdout.strip()


def nbctl(*args):
    return sh('ovn-nbctl', *args)


def sbctl(*args):
    return sh('ovn-sbctl', *args)


def vsctl(*args):
    return sh('ovs-vsctl', *args)


def wait_for(predicate, timeout=30, what='condition'):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.5)
    raise AssertionError('timed out waiting for %s' % what)


def metadata_mac(network_id):
    digest = hashlib.sha1(network_id.encode()).hexdigest()[:10]
    return '02:' + ':'.join(digest[i : i + 2] for i in range(0, 10, 2))


def veth_names(network_id):
    id10 = network_id.replace('-', '')[:10]
    return 'ovm%s0' % id10, 'ovm%s1' % id10


def namespaces():
    return sh('ip', 'netns', 'list')


class Agent(object):
    def __init__(self, conf, log_path):
        self.conf = conf
        self.log_path = log_path
        self.proc = None
        self.env = dict(os.environ, PYTHONPATH=ROOT)

    def _cmd(self, name):
        return [
            sys.executable,
            '-m',
            'ovirt_ovn_metadata_agent',
            '--config',
            self.conf,
            name,
        ]

    def start(self):
        with open(self.log_path, 'a') as log:
            self.proc = subprocess.Popen(
                self._cmd('run'),
                stdout=log,
                stderr=subprocess.STDOUT,
                env=self.env,
            )

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            self.proc.wait(timeout=30)

    def command(self, name):
        return subprocess.run(
            self._cmd(name),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            env=self.env,
            check=False,
        )

    def log(self):
        with open(self.log_path) as f:
            return f.read()


def dynamic_ip(port):
    addresses = nbctl('get', 'Logical_Switch_Port', port, 'dynamic_addresses')
    tokens = addresses.strip('"').split()
    return tokens[1] if len(tokens) > 1 else None


@pytest.fixture(scope='module')
def network():
    nbctl('--if-exists', 'ls-del', SWITCH)
    nbctl(
        'ls-add',
        SWITCH,
        '--',
        'set',
        'Logical_Switch',
        SWITCH,
        'other_config:subnet=10.0.0.0/24',
        'external_ids:ovn_metadata_enabled=True',
    )
    network_id = nbctl(
        '--bare', '--columns=_uuid', 'find', 'Logical_Switch', 'name=' + SWITCH
    )
    meta_port = 'ovnmeta-' + network_id
    nbctl(
        'lsp-add',
        SWITCH,
        meta_port,
        '--',
        'lsp-set-type',
        meta_port,
        'localport',
        '--',
        'lsp-set-addresses',
        meta_port,
        '%s %s' % (metadata_mac(network_id), META_IP),
        '--',
        'set',
        'Logical_Switch_Port',
        meta_port,
        'external_ids:ovirt_device_owner="ovirt:metadata"',
        'external_ids:ovirt_network_id=%s' % network_id,
        'external_ids:ovirt_metadata_cidrs="%s/24"' % META_IP,
        'external_ids:ovirt_mtu=1442',
    )
    nbctl(
        'lsp-add',
        SWITCH,
        VM_PORT,
        '--',
        'lsp-set-addresses',
        VM_PORT,
        '%s dynamic' % VM_MAC,
        '--',
        'set',
        'Logical_Switch_Port',
        VM_PORT,
        'external_ids:ovirt_device_id=%s' % VNIC_ID,
    )
    vm_ip = wait_for(
        lambda: dynamic_ip(VM_PORT), what='dynamic address of the VM port'
    )
    yield network_id, vm_ip
    nbctl('--if-exists', 'ls-del', SWITCH)


def chassis_bound(port):
    chassis_uuid = sbctl(
        '--bare',
        '--columns=chassis',
        'find',
        'Port_Binding',
        'logical_port=' + port,
    )
    if not chassis_uuid:
        return False
    name = sbctl('--bare', '--columns=name', 'list', 'Chassis', chassis_uuid)
    return name == CHASSIS


def disable_tx_offload(ns, dev):
    """The userspace datapath reads veth frames with partial checksums
    through AF_PACKET; compute them in the sender instead."""
    sh('ip', 'netns', 'exec', ns, 'ethtool', '-K', dev, 'tx', 'off')


@pytest.fixture(scope='module')
def vm(network):
    network_id, vm_ip = network
    sh('ip', 'netns', 'del', VM_NS, check=False)
    vsctl('--if-exists', 'del-port', VM_HOST_VETH)
    sh('ip', 'netns', 'add', VM_NS)
    peer = ['type', 'veth', 'peer', 'name', VM_NS_VETH]
    sh('ip', 'link', 'add', VM_HOST_VETH, *peer)
    sh('ip', 'link', 'set', VM_NS_VETH, 'netns', VM_NS)
    vsctl(
        'add-port',
        'br-int',
        VM_HOST_VETH,
        '--',
        'set',
        'Interface',
        VM_HOST_VETH,
        'external_ids:iface-id=' + VM_PORT,
    )
    sh('ip', 'link', 'set', VM_HOST_VETH, 'up')
    for args in (
        ['link', 'set', VM_NS_VETH, 'address', VM_MAC],
        ['link', 'set', VM_NS_VETH, 'mtu', '1442'],
        ['link', 'set', VM_NS_VETH, 'up'],
        ['link', 'set', 'lo', 'up'],
        ['addr', 'add', vm_ip + '/24', 'dev', VM_NS_VETH],
        ['route', 'add', '169.254.169.254/32', 'via', META_IP],
    ):
        sh('ip', '-n', VM_NS, *args)
    disable_tx_offload(VM_NS, VM_NS_VETH)
    wait_for(
        lambda: chassis_bound(VM_PORT), what='VM port bound to the chassis'
    )
    yield network_id, vm_ip
    vsctl('--if-exists', 'del-port', VM_HOST_VETH)
    sh('ip', 'netns', 'del', VM_NS, check=False)


@pytest.fixture(scope='module')
def agent(vm):
    """The agent with its state in /var/tmp: haproxy runs as
    ovirt-ovn-metadata and must reach the socket, which pytest's 0700
    tmpdirs do not allow."""
    workdir = tempfile.mkdtemp(prefix='ovn-meta-func-', dir='/var/tmp')
    os.chmod(workdir, 0o755)
    state = os.path.join(workdir, 'state')
    conf = os.path.join(workdir, 'agent.conf')
    secret = os.path.join(workdir, 'engine.secret')
    with open(secret, 'w') as f:
        f.write('unused\n')
    vendor_dir = os.path.join(workdir, 'vendor-data.d')
    os.mkdir(vendor_dir)
    with open(os.path.join(vendor_dir, 'default.json'), 'w') as f:
        json.dump(VENDOR_DATA, f)

    # Drop-in directories in workdir, not the host's /usr/lib and /etc.
    def dirs(*options):
        return ''.join(
            '%s=%s\n' % (option, os.path.join(workdir, path))
            for option, path in options
        )

    # There is no engine: VM data comes from the payload copy only.
    with open(conf, 'w') as f:
        f.write(
            '[DEFAULT]\nstate-dir=%s\nteardown-grace=%d\n'
            'resync-interval=%d\nlog-level=DEBUG\n'
            '[ENGINE]\nurl=https://engine.invalid/ovirt-engine\n'
            'password-file=%s\ndatacenter=FuncDC\ntimeout=2\nretries=0\n'
            '[METADATA]\nimdsv2=optional\n' % (state, GRACE, RESYNC, secret)
        )
        f.write(
            dirs(
                ('ec2-providers-dir', 'ec2-meta.d'),
                ('package-ec2-providers-dir', 'lib/ec2-meta.d'),
            )
        )
        f.write('[VENDORDATA]\nstatic-dir=%s\n' % vendor_dir)
        f.write(
            dirs(
                ('package-static-dir', 'lib/vendor-data.d'),
                ('targets-dir', 'vendor-targets.d'),
                ('package-targets-dir', 'lib/vendor-targets.d'),
            )
        )
    instance = Agent(conf, os.path.join(workdir, 'agent.log'))
    instance.start()
    yield instance, state
    instance.stop()
    instance.command('cleanup')
    print(instance.log())
    shutil.rmtree(workdir, ignore_errors=True)


def haproxy_pid(state, network_id):
    try:
        with open(os.path.join(state, network_id + '.pid')) as f:
            pid = int(f.read().split()[0])
    except (IOError, ValueError):
        return None
    return pid if os.path.exists('/proc/%d' % pid) else None


def curl(path, extra_headers=(), method='GET'):
    """(status, body) of a request to http://169.254.169.254<path> from the
    VM."""
    cmd = ['ip', 'netns', 'exec', VM_NS, 'curl', '-sS', '-m', '10']
    cmd += ['-X', method, '-w', '\n%{http_code}']
    for header in extra_headers:
        cmd += ['-H', header]
    cmd.append('http://169.254.169.254' + path)
    body, _, code = sh(*cmd).rpartition('\n')
    return int(code), body


def curl_identity(extra_headers=()):
    return curl('/_debug/identity', extra_headers)


def identity_ok():
    code, body = curl_identity()
    return json.loads(body) if code == 200 else None


def ready(agent, network_id):
    _, state = agent
    ns = 'ovnmeta-' + network_id

    def check():
        return ns in namespaces() and haproxy_pid(state, network_id)

    pid = wait_for(check, timeout=60, what='netns and haproxy')
    disable_tx_offload(ns, veth_names(network_id)[1])
    return pid


def test_datapath_has_network_id(vm):
    network_id, _ = vm
    ids = sbctl(
        '--bare',
        '--columns=external_ids',
        'find',
        'Datapath_Binding',
        'external_ids:logical-switch=' + network_id,
    )
    assert network_id in ids


def test_provisioned(agent, vm):
    network_id, _ = vm
    ready(agent, network_id)
    host_veth, _ = veth_names(network_id)
    assert host_veth in vsctl('list-ports', 'br-int')
    iface_id = vsctl('get', 'Interface', host_veth, 'external_ids:iface-id')
    assert iface_id.strip('"') == 'ovnmeta-' + network_id


def test_identity(agent, vm):
    network_id, vm_ip = vm
    ready(agent, network_id)
    identity = wait_for(identity_ok, what='identity response')
    assert identity == {
        'network_id': network_id,
        'ip': vm_ip,
        'mac': VM_MAC,
        'logical_port': VM_PORT,
        'vnic_id': VNIC_ID,
        'port_security': False,
    }


def test_forged_headers_are_replaced(agent, vm):
    network_id, vm_ip = vm
    ready(agent, network_id)
    code, body = curl_identity(
        [
            'X-oVirt-Network-ID: 00000000-0000-0000-0000-000000000000',
            'X-oVirt-IP: 10.0.0.99',
            'X-oVirt-Metadata-Key: forged',
        ]
    )
    assert code == 200
    identity = json.loads(body)
    assert identity['network_id'] == network_id
    assert identity['ip'] == vm_ip


def test_neighbor_entry_stays(agent, vm):
    network_id, vm_ip = vm
    ready(agent, network_id)
    assert identity_ok()
    ns = 'ovnmeta-' + network_id
    assert VM_MAC in sh('ip', '-n', ns, 'neigh', 'show', vm_ip).lower()
    time.sleep(NEIGH_WAIT)
    assert VM_MAC in sh('ip', '-n', ns, 'neigh', 'show', vm_ip).lower()
    assert identity_ok()


def test_haproxy_restarted_after_kill(agent, vm):
    network_id, _ = vm
    _, state = agent
    pid = ready(agent, network_id)
    os.kill(pid, signal.SIGKILL)

    def restarted():
        new_pid = haproxy_pid(state, network_id)
        return new_pid if new_pid and new_pid != pid else None

    wait_for(restarted, timeout=RESYNC * 4 + 10, what='haproxy restart')
    ready(agent, network_id)
    assert wait_for(identity_ok, what='identity after restart')


def test_agent_restart_keeps_haproxy(agent, vm):
    network_id, _ = vm
    instance, state = agent
    pid = ready(agent, network_id)
    instance.stop()
    assert haproxy_pid(state, network_id) == pid
    instance.start()
    time.sleep(RESYNC * 2)
    assert haproxy_pid(state, network_id) == pid
    assert wait_for(identity_ok, what='identity after agent restart')
    assert 'Adopted haproxy of network %s' % network_id in instance.log()


def test_status_command(agent, vm):
    network_id, _ = vm
    instance, _ = agent
    ready(agent, network_id)
    result = instance.command('status')
    assert result.returncode == 0, result.stdout
    assert network_id in result.stdout
    assert 'SB connected' in result.stdout


# Phase 3: the vdsm hook reports a VM start with the payload ISO the engine
# attached (a captured one, tests/fixtures/engine/full); the agent serves
# its data while the engine is unreachable.

HOOK_VM_ID = '34f1a248-f425-4b85-b2c0-ca428b7945e4'
FIXTURES = os.path.join(ROOT, 'tests', 'fixtures')
PAYLOAD_DIR = '/run/vdsm/payload'


def hook_module():
    import importlib.util  # pylint: disable=import-outside-toplevel

    spec = importlib.util.spec_from_file_location(
        'ovirt_ovn_metadata_hook',
        os.path.join(ROOT, 'vdsm_hooks', 'ovirt_ovn_metadata_hook.py'),
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope='module')
def started(agent, vm):
    """The hook ran for a VM whose NIC is the VM port, with the payload ISO
    of the "full" fixture; (hook answer, domain XML after the hook)."""
    import gzip  # pylint: disable=import-outside-toplevel
    import xml.dom.minidom  # pylint: disable=import-outside-toplevel

    network_id, _ = vm
    _, state = agent
    ready(agent, network_id)
    os.makedirs(PAYLOAD_DIR, exist_ok=True)
    iso = os.path.join(PAYLOAD_DIR, HOOK_VM_ID + '.img')
    image = os.path.join(FIXTURES, 'engine', 'full', 'payload.img.gz')
    with gzip.open(image, 'rb') as src, open(iso, 'wb') as dst:
        shutil.copyfileobj(src, dst)
    with open(os.path.join(FIXTURES, 'hook', 'x86-payload.xml')) as f:
        text = f.read().replace('56:6f:83:94:00:0c', VM_MAC)
    hook = hook_module()
    control = os.path.join(state, 'control.sock')
    answers = []

    def ask(request):
        answers.append(hook.ask_agent(request, path=control))
        return answers[-1]

    domxml = xml.dom.minidom.parseString(text)
    hook.process(domxml, 'auto', ask=ask)
    yield answers[0], domxml
    os.unlink(iso)


def test_versions_without_engine(agent, vm):
    network_id, _ = vm
    ready(agent, network_id)
    code, body = curl('/openstack')
    assert code == 200 and body.split('\n')[-1] == 'latest'
    code, body = curl('/latest')
    assert (code, body) == (200, 'meta-data/\nuser-data')


def test_hook_enables_metadata(started):
    answer, domxml = started
    assert answer == {
        'metadata': True,
        'eject_iso': True,
        'dmi_field': 'asset',
    }
    chassis = domxml.getElementsByTagName('chassis')[0]
    entry = chassis.getElementsByTagName('entry')[0]
    assert entry.getAttribute('name') == 'asset'
    assert entry.firstChild.nodeValue == 'OpenStack Compute'
    sources = [
        s.getAttribute('file') for s in domxml.getElementsByTagName('source')
    ]
    assert not any(s.startswith(PAYLOAD_DIR) for s in sources)
    # Both CD-ROMs keep an empty <source> (vdsm needs it on restore).
    cdroms = [
        d
        for d in domxml.getElementsByTagName('disk')
        if d.getAttribute('device') == 'cdrom'
    ]
    assert [
        [s.getAttribute('file') for s in d.getElementsByTagName('source')]
        for d in cdroms
    ] == [[''], ['']]


def test_payload_copy(agent, started):
    _, state = agent
    copy = os.path.join(state, 'payload', HOOK_VM_ID)
    assert os.stat(copy).st_mode & 0o777 == 0o700
    meta = os.path.join(copy, 'openstack', 'latest', 'meta_data.json')
    assert os.path.isfile(meta)


def test_meta_data_from_payload(started, vm):
    code, body = curl('/openstack/latest/meta_data.json')
    assert code == 200, body
    md = json.loads(body)
    assert md['uuid'] == HOOK_VM_ID
    assert md['hostname'] == 'full-vm'
    assert sorted(md['public_keys']) == ['key-0', 'key-1']
    assert 'random_seed' in md


def test_user_data_from_payload(started):
    code, body = curl('/openstack/latest/user_data')
    assert code == 200
    assert body.startswith('#cloud-config\n')
    assert 'password: secret' in body
    assert 'NoCloud' not in body
    assert 'touch /tmp/custom-runcmd' in body


def test_ec2_from_payload(started, vm):
    _, vm_ip = vm
    assert curl('/latest/meta-data/instance-id') == (200, HOOK_VM_ID)
    assert curl('/latest/meta-data/local-ipv4') == (200, vm_ip)
    code, body = curl('/latest/meta-data/public-keys/')
    assert (code, body) == (200, '0=key-0\n1=key-1')


def test_unknown_path(started):
    assert curl('/openstack/latest/password')[0] == 404


# Phase 4: IMDSv2 tokens (imdsv2=optional) and static vendor_data, through
# haproxy, without the engine.

TOKEN_PATH = '/latest/api/token'
INSTANCE_ID = '/latest/meta-data/instance-id'


def test_imdsv2_token(started):
    code, token = curl(
        TOKEN_PATH, ['X-aws-ec2-metadata-token-ttl-seconds: 60'], 'PUT'
    )
    assert code == 200 and token
    header = 'X-aws-ec2-metadata-token: ' + token
    assert curl(INSTANCE_ID, [header]) == (200, HOOK_VM_ID)
    # optional: no token is fine, a bad one is not.
    assert curl(INSTANCE_ID) == (200, HOOK_VM_ID)
    bad = 'X-aws-ec2-metadata-token: ' + token[:-2] + 'xx'
    assert curl(INSTANCE_ID, [bad])[0] == 401
    # OpenStack paths ignore tokens.
    assert curl('/openstack/latest/meta_data.json', [bad])[0] == 200


def test_imdsv2_put_errors(started):
    ttl = 'X-aws-ec2-metadata-token-ttl-seconds: '
    assert curl(TOKEN_PATH, [ttl + '0'], 'PUT')[0] == 400
    assert curl(TOKEN_PATH, [ttl + '21601'], 'PUT')[0] == 400
    assert curl(TOKEN_PATH, method='PUT')[0] == 400
    forwarded = ['X-Forwarded-For: 10.0.0.1', ttl + '60']
    assert curl(TOKEN_PATH, forwarded, 'PUT')[0] == 403
    assert curl('/latest/meta-data/', [ttl + '60'], 'PUT')[0] == 405
    assert curl(INSTANCE_ID, method='DELETE')[0] == 405


def test_vendor_data_static(started):
    code, body = curl('/openstack/latest/vendor_data.json')
    assert code == 200 and json.loads(body) == VENDOR_DATA
    code, body = curl('/openstack/latest/vendor_data2.json')
    assert code == 200 and json.loads(body) == {'static': VENDOR_DATA}


# Phase 4.1: a cloud-init part of a package and a target on a unix socket,
# added while the agent runs.

PACKAGE_PART = '#!/bin/sh\necho from-package\n'
TARGET_ANSWER = {'cloud-init': '#cloud-config\nfrom: target\n', 'id': 1}


class TargetHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers['Content-Length'])
        self.server.requests.append(json.loads(self.rfile.read(length)))
        body = json.dumps(self.server.answer).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TargetServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def start_target(sock, answer):
    srv = TargetServer(sock, TargetHandler)
    srv.requests = []
    srv.answer = answer
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def named(part):
    """(file name, payload) of a part named by the agent."""
    message = email.message_from_string(part)
    assert message.get_content_type() == 'text/x-not-multipart'
    return message.get_filename(), message.get_payload()


def put(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        f.write(text)
    os.chmod(path, 0o644)


def test_vendor_data_dropins(agent, started):
    _, state = agent
    workdir = os.path.dirname(state)
    part = os.path.join(workdir, 'lib', 'vendor-data.d', '50-pkg.sh')
    target = os.path.join(workdir, 'lib', 'vendor-targets.d', 'mon.conf')
    sock = os.path.join(workdir, 'mon.sock')
    srv = start_target(sock, TARGET_ANSWER)
    try:
        put(part, PACKAGE_PART)
        put(target, '[TARGET]\nurl=unix:%s\n' % sock)
        own = VENDOR_DATA['cloud-init']
        code, body = curl('/openstack/latest/vendor_data.json')
        assert code == 200, body
        static = json.loads(body)
        package, rest = static['cloud-init'][0], static['cloud-init'][1:]
        assert rest == [own]
        assert named(package) == ('50-pkg.sh', PACKAGE_PART)
        code, body = curl('/openstack/latest/vendor_data2.json')
        assert code == 200, body
        data = json.loads(body)
        parts = data.pop('cloud-init')
        assert data == {'static': static, 'mon': TARGET_ANSWER}
        assert [named(p) for p in parts] == [
            ('mon-1', TARGET_ANSWER['cloud-init'])
        ]
        assert srv.requests[0]['instance-id'] == HOOK_VM_ID
        assert srv.requests[0]['vm-id'] == HOOK_VM_ID
    finally:
        srv.shutdown()
        srv.server_close()
        for path in (part, target, sock):
            if os.path.exists(path):
                os.unlink(path)


# Phase 4.2: an EC2 meta-data provider on a unix socket.

PROVIDER_ANSWER = {
    'autoscaling': {'target-lifecycle-state': 'InService'},
    'spot': {'termination-time': '2026-12-25T10:00:00Z'},
}


def test_ec2_provider(agent, started):
    _, state = agent
    workdir = os.path.dirname(state)
    conf = os.path.join(workdir, 'lib', 'ec2-meta.d', 'autoscaling.conf')
    sock = os.path.join(workdir, 'asg.sock')
    srv = start_target(sock, PROVIDER_ANSWER)
    try:
        put(
            conf,
            '[EC2]\nurl=unix:%s\npaths=autoscaling,spot\ncache-ttl=1\n' % sock,
        )
        code, body = curl('/latest/meta-data/')
        assert code == 200, body
        assert 'autoscaling/' in body.split('\n')
        state_path = '/latest/meta-data/autoscaling/target-lifecycle-state'
        assert curl(state_path) == (200, 'InService')
        code, token = curl(
            TOKEN_PATH, ['X-aws-ec2-metadata-token-ttl-seconds: 60'], 'PUT'
        )
        assert code == 200
        srv.answer = {'autoscaling': {'target-lifecycle-state': 'Terminated'}}
        time.sleep(1.5)
        header = 'X-aws-ec2-metadata-token: ' + token
        assert curl(state_path, [header]) == (200, 'Terminated')
        assert curl('/2009-04-04/meta-data/autoscaling/')[0] == 404
        assert srv.requests[0]['vm-id'] == HOOK_VM_ID
    finally:
        srv.shutdown()
        srv.server_close()
        for path in (conf, sock):
            if os.path.exists(path):
                os.unlink(path)


def test_teardown_after_grace(agent, vm):
    network_id, _ = vm
    _, state = agent
    ready(agent, network_id)
    vsctl('del-port', VM_HOST_VETH)
    ns = 'ovnmeta-' + network_id
    time.sleep(GRACE / 2.0)
    assert ns in namespaces()
    wait_for(
        lambda: ns not in namespaces(),
        timeout=GRACE + RESYNC * 4 + 10,
        what='netns removal',
    )
    assert haproxy_pid(state, network_id) is None
    host_veth, _ = veth_names(network_id)
    assert host_veth not in vsctl('list-ports', 'br-int')
