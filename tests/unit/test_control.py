import json
import os
import socket
import threading
from unittest import mock

import pytest

from ovirt_ovn_metadata_agent import constants
from ovirt_ovn_metadata_agent.control import server as control
from ovirt_ovn_metadata_agent.engine.client import EngineError
from ovirt_ovn_metadata_agent.ovn import sb as sb_mod

from . import engine_fixtures as fx
from .fakes import NETWORK_ID
from .metadata_env import VM_ID
from .metadata_env import Env

MAC = '56:6f:00:00:00:01'
EJECT = {'metadata': True, 'eject_iso': True, 'dmi_field': 'asset'}
KEEP = {'metadata': True, 'eject_iso': False, 'dmi_field': 'asset'}
PORT = sb_mod.VifPort(
    logical_port='vm1',
    mac=MAC,
    chassis='host-1',
    vnic_id='vnic-1',
    datapath='dp',
)


class Setup(object):
    def __init__(self, tmpdir, scenario='full', ports=True, **cfg):
        self.env = Env(tmpdir, scenario=scenario, **cfg)
        self.sb = mock.Mock()
        self.sb.find_vifs_by_macs.return_value = (
            [(NETWORK_ID, PORT)] if ports else []
        )
        self.locator = mock.Mock()
        self.image = fx.payload_image(scenario, tmpdir)
        self.control = control.Control(
            self.env.cfg,
            self.sb,
            self.env.payloads,
            self.env.vms,
            self.locator,
            self.env.rest,
            clock=self.env.clock,
        )

    def start(self, with_iso=True, received=None, **overrides):
        request = {
            'op': 'vm_start',
            'vm_id': VM_ID,
            'macs': [MAC.upper(), '56:6f:00:00:00:99'],
            'payload_iso': self.image if with_iso else None,
        }
        request.update(overrides)
        return self.control.handle(request, received)


def test_no_metadata_network(tmpdir):
    setup = Setup(tmpdir, ports=False)
    assert setup.start() == {'metadata': False}
    assert setup.env.vms.get(VM_ID) is None
    assert not setup.env.payloads.has(VM_ID)


def test_sb_not_ready(tmpdir):
    setup = Setup(tmpdir)
    setup.sb.find_vifs_by_macs.side_effect = sb_mod.NotReady('no SB')
    assert setup.start() == {'metadata': False}


def test_payload_captured_and_ejected(tmpdir):
    setup = Setup(tmpdir)
    assert setup.start() == EJECT
    assert setup.env.payloads.load(VM_ID).meta_data['hostname'] == 'full-vm'
    record = setup.env.vms.get(VM_ID)
    assert record.payload and record.macs == (MAC,)
    setup.locator.seed.assert_called_once_with(VM_ID, [MAC])
    assert setup.env.rest.invalidated == [VM_ID]
    setup.sb.find_vifs_by_macs.assert_called_once_with(
        [MAC.upper(), '56:6f:00:00:00:99']
    )


def test_keep_iso(tmpdir):
    setup = Setup(tmpdir, hook_cloud_init_iso='keep', hook_dmi_field='product')
    answer = setup.start()
    assert answer['eject_iso'] is False
    assert answer['dmi_field'] == 'product'
    assert setup.env.vms.get(VM_ID).payload


def test_capture_failure_keeps_iso(tmpdir):
    setup = Setup(tmpdir)
    assert setup.start()['eject_iso'] is True
    bad = tmpdir.join('bad.img')
    bad.write('junk')
    assert setup.start(payload_iso=str(bad)) == KEEP
    assert not setup.env.vms.get(VM_ID).payload
    assert not setup.env.payloads.has(VM_ID)


def test_no_payload_discards_old_copy(tmpdir):
    setup = Setup(tmpdir)
    setup.start()
    answer = setup.start(with_iso=False)
    assert answer['metadata'] and not answer['eject_iso']
    assert not setup.env.payloads.has(VM_ID)
    assert not setup.env.vms.get(VM_ID).payload


def test_deadline_passed_skips_copy(tmpdir):
    setup = Setup(tmpdir)
    received = setup.env.clock.now - constants.CONTROL_DEADLINE
    answer = setup.start(received=received)
    assert answer['metadata'] and not answer['eject_iso']
    assert not setup.env.payloads.has(VM_ID)


@pytest.mark.parametrize(
    'run_once, metadata',
    [(False, True), (True, False), (EngineError('down'), False)],
    ids=['normal', 'run-once', 'engine-down'],
)
def test_payload_mode_off(tmpdir, run_once, metadata):
    setup = Setup(tmpdir, metadata_payload_mode='off')
    setup.env.rest.run_once_answer = run_once
    answer = setup.start()
    assert answer['metadata'] is metadata
    if metadata:
        assert answer['eject_iso'] is True
        assert not setup.env.vms.get(VM_ID).payload
    assert not setup.env.payloads.has(VM_ID)


def test_payload_mode_off_without_iso(tmpdir):
    setup = Setup(tmpdir, metadata_payload_mode='off')
    setup.env.rest.run_once_answer = True
    assert setup.start(with_iso=False)['metadata'] is True


def test_payload_mode_off_no_time_for_engine(tmpdir):
    setup = Setup(tmpdir, metadata_payload_mode='off')
    received = setup.env.clock.now - constants.CONTROL_DEADLINE
    assert setup.start(received=received) == {'metadata': False}


@pytest.mark.parametrize(
    'request_',
    [
        None,
        [],
        {'op': 'other'},
        {'op': 'vm_start', 'vm_id': 'x', 'macs': [], 'payload_iso': None},
        {'op': 'vm_start', 'vm_id': VM_ID, 'macs': 'm', 'payload_iso': None},
        {'op': 'vm_start', 'vm_id': VM_ID, 'macs': [1], 'payload_iso': None},
        {'op': 'vm_start', 'vm_id': VM_ID, 'macs': [], 'payload_iso': 5},
    ],
)
def test_invalid_requests(tmpdir, request_):
    setup = Setup(tmpdir)
    assert 'error' in setup.control.handle(request_)
    setup.sb.find_vifs_by_macs.assert_not_called()


# The socket.


@pytest.fixture
def served(tmpdir):
    path = os.path.join(str(tmpdir), 'c.sock')
    if len(path) > 100:
        pytest.skip('tmpdir path too long for a unix socket')
    setup = Setup(tmpdir)
    srv = control.ControlServer(path, setup.control)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield setup, path
    srv.shutdown()
    srv.server_close()


def exchange(path, data):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(5)
    sock.connect(path)
    sock.sendall(data)
    reply = b''
    while not reply.endswith(b'\n'):
        chunk = sock.recv(4096)
        if not chunk:
            break
        reply += chunk
    sock.close()
    return json.loads(reply.decode('utf-8'))


def test_socket_round_trip(served):
    setup, path = served
    assert os.stat(path).st_mode & 0o777 == 0o660
    request = {
        'op': 'vm_start',
        'vm_id': VM_ID,
        'macs': [MAC],
        'payload_iso': setup.image,
    }
    assert exchange(path, (json.dumps(request) + '\n').encode()) == EJECT


def test_socket_bad_json(served):
    _, path = served
    assert exchange(path, b'{not json\n') == {'error': 'bad request'}


def test_socket_internal_error(served):
    setup, path = served
    setup.sb.find_vifs_by_macs.side_effect = RuntimeError('boom')
    request = {'op': 'vm_start', 'vm_id': VM_ID, 'macs': [MAC]}
    answer = exchange(path, (json.dumps(request) + '\n').encode())
    assert answer == {'error': 'internal error'}


def test_hook_ask_agent(served):
    """The hook's client against the real server."""
    setup, path = served
    hook = load_hook()
    answer = hook.ask_agent(
        {'op': 'vm_start', 'vm_id': VM_ID, 'macs': [MAC], 'payload_iso': None},
        path=path,
    )
    assert answer['metadata'] is True
    assert setup.env.vms.get(VM_ID) is not None


def load_hook():
    from .test_hook import hook_module

    return hook_module()
