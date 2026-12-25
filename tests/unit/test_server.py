import http.client
import json
import logging
import os
import socket
import threading
from unittest import mock

import pytest

from ovirt_ovn_metadata_agent.haproxy import keys
from ovirt_ovn_metadata_agent.metadata import api
from ovirt_ovn_metadata_agent.metadata import identity
from ovirt_ovn_metadata_agent.metadata import server

from .fakes import NETWORK_ID
from .fakes import NETWORK_ID2
from .fakes import make_config

KEY = 'secret-key-0123456789abcdefghijklmnopqrstuvw'
IP = '10.0.0.5'
IDENTITY = identity.Identity(
    network_id=NETWORK_ID,
    ip=IP,
    mac='56:6f:00:00:00:01',
    logical_port='vm1',
    vnic_id='vnic-1',
)


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__('localhost')
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(self.path)


def make_server(path, debug=True, **cfg):
    store = keys.KeyStore()
    store.set(NETWORK_ID, KEY)
    resolver = mock.Mock()
    resolver.resolve.return_value = IDENTITY
    locator = mock.Mock()
    locator.vm_id_by_mac.return_value = None
    metadata_api = api.MetadataApi(
        make_config(**cfg), locator, None, None, None, debug=debug
    )
    return server.MetadataServer(path, store, resolver, metadata_api)


@pytest.fixture
def srv(tmpdir):
    path = os.path.join(str(tmpdir), 's')
    if len(path) > 100:
        pytest.skip('tmpdir path too long for a unix socket')
    instance = make_server(path)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    yield instance
    instance.shutdown()
    instance.server_close()


def request(srv, path='/_debug/identity', headers=None):
    conn = UnixConnection(srv.server_address)
    conn.request('GET', path, headers=headers or {})
    response = conn.getresponse()
    body = response.read()
    conn.close()
    return response.status, body


def good_headers(**overrides):
    headers = {
        'X-oVirt-Network-ID': NETWORK_ID,
        'X-oVirt-IP': IP,
        'X-oVirt-Metadata-Key': KEY,
    }
    headers.update(overrides)
    return {k: v for k, v in headers.items() if v is not None}


def test_socket_mode(srv):
    assert os.stat(srv.server_address).st_mode & 0o777 == 0o660


def test_debug_identity(srv):
    status, body = request(srv, headers=good_headers())
    assert status == 200
    assert json.loads(body.decode()) == IDENTITY._asdict()
    srv.resolver.resolve.assert_called_once_with(NETWORK_ID, IP)


@pytest.mark.parametrize(
    'missing', ['X-oVirt-Network-ID', 'X-oVirt-IP', 'X-oVirt-Metadata-Key']
)
def test_missing_header(srv, missing):
    status, _ = request(srv, headers=good_headers(**{missing: None}))
    assert status == 400
    srv.resolver.resolve.assert_not_called()


def test_wrong_key(srv):
    status, _ = request(
        srv, headers=good_headers(**{'X-oVirt-Metadata-Key': 'wrong'})
    )
    assert status == 403
    srv.resolver.resolve.assert_not_called()


def test_unknown_network(srv):
    status, _ = request(
        srv, headers=good_headers(**{'X-oVirt-Network-ID': NETWORK_ID2})
    )
    assert status == 403


def test_unresolved_client(srv):
    srv.resolver.resolve.return_value = None
    status, _ = request(srv, headers=good_headers())
    assert status == 404


def test_unknown_vm(srv):
    status, _ = request(
        srv, '/openstack/latest/meta_data.json', headers=good_headers()
    )
    assert status == 404
    srv.api.locator.vm_id_by_mac.assert_called_once_with(
        IDENTITY.mac, IDENTITY.vnic_id
    )


def test_api_response(srv):
    status, body = request(srv, '/openstack', headers=good_headers())
    assert status == 200
    assert body.decode().splitlines()[-1] == 'latest'


@pytest.mark.parametrize('method', ['POST', 'PUT', 'DELETE'])
def test_other_methods(srv, method):
    conn = UnixConnection(srv.server_address)
    conn.request(method, '/openstack', body='x', headers=good_headers())
    response = conn.getresponse()
    response.read()
    conn.close()
    assert response.status == 405
    assert response.getheader('Allow') == 'GET, HEAD'


def test_head_has_no_body(srv):
    conn = UnixConnection(srv.server_address)
    conn.request('HEAD', '/openstack', headers=good_headers())
    response = conn.getresponse()
    assert response.status == 200
    assert int(response.getheader('Content-Length')) > 0
    assert response.read() == b''
    conn.close()


def test_debug_path_off(tmpdir):
    path = os.path.join(str(tmpdir), 's')
    if len(path) > 100:
        pytest.skip('tmpdir path too long for a unix socket')
    instance = make_server(path, debug=False)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    try:
        status, _ = request(instance, headers=good_headers())
    finally:
        instance.shutdown()
        instance.server_close()
    assert status == 404


def test_resolver_error_is_500(srv):
    srv.resolver.resolve.side_effect = RuntimeError('boom')
    status, _ = request(srv, headers=good_headers())
    assert status == 500


def test_key_not_logged(srv, caplog):
    caplog.set_level(logging.DEBUG)
    request(srv, headers=good_headers())
    request(srv, headers=good_headers(**{'X-oVirt-Metadata-Key': KEY + 'x'}))
    request(srv, headers=good_headers(**{'X-oVirt-IP': None}))
    text = '\n'.join(r.getMessage() for r in caplog.records)
    assert 'status=200' in text
    assert 'status=403' in text
    assert KEY not in text
