"""IMDSv2: tokens, the API with [METADATA] imdsv2, PUT through the
server."""

import base64
import os
import threading

import pytest

from ovirt_ovn_metadata_agent.metadata import imds

from .fakes import NETWORK_ID
from .metadata_env import VM_ID
from .metadata_env import Clock
from .metadata_env import Env
from .test_api import CLIENT
from .test_api import make_api
from .test_server import KEY
from .test_server import UnixConnection
from .test_server import make_server

TOKEN = 'X-aws-ec2-metadata-token'
TTL = 'X-aws-ec2-metadata-token-ttl-seconds'
OTHER_VM = '11111111-2222-3333-4444-555555555555'


# Tokens.


def test_token_valid_for_its_vm_until_expiry():
    clock = Clock(1000.0)
    tokens = imds.Tokens(clock=clock)
    token = tokens.issue(VM_ID, 60)
    assert tokens.valid(token, VM_ID)
    assert not tokens.valid(token, OTHER_VM)
    clock.now = 1059.9
    assert tokens.valid(token, VM_ID)
    clock.now = 1060.0
    assert not tokens.valid(token, VM_ID)


def test_token_of_another_agent_or_forged():
    token = imds.Tokens().issue(VM_ID, 60)
    assert not imds.Tokens().valid(token, VM_ID)
    tokens = imds.Tokens(secret=b's' * 32)
    good = base64.urlsafe_b64decode(tokens.issue(VM_ID, 60)).decode()
    vm, expires, mac = good.split('|')
    longer = '%s|%d|%s' % (vm, int(expires) + 3600, mac)
    forged = base64.urlsafe_b64encode(longer.encode()).decode()
    assert not tokens.valid(forged, VM_ID)
    for junk in ('', 'not base64!', base64.b64encode(b'a|b').decode()):
        assert not tokens.valid(junk, VM_ID)


@pytest.mark.parametrize('value', ['1', '21600', ' 300 '])
def test_ttl_in_range(value):
    assert imds.parse_ttl(value) == int(value)


@pytest.mark.parametrize('value', [None, '', '0', '21601', '-5', 'x', '1.5'])
def test_ttl_out_of_range(value):
    with pytest.raises(imds.BadTtl):
        imds.parse_ttl(value)


# API.


def imds_api(tmpdir, mode='optional', clock=None):
    env = Env(tmpdir, metadata_imdsv2=mode)
    env.start()
    return make_api_with_tokens(env, clock or Clock(1000.0))


def make_api_with_tokens(env, clock):
    metadata_api = make_api(env)
    metadata_api.tokens = imds.Tokens(clock=clock)
    return metadata_api


def put(metadata_api, headers, path='/latest/api/token', client=CLIENT):
    return metadata_api.handle(path, client, 'PUT', lower(headers))


def get(metadata_api, path, headers=None, client=CLIENT):
    return metadata_api.handle(path, client, 'GET', lower(headers or {}))


def lower(headers):
    return dict((k.lower(), v) for k, v in headers.items())


def test_issue_and_use(tmpdir):
    clock = Clock(1000.0)
    metadata_api = imds_api(tmpdir, clock=clock)
    response = put(metadata_api, {TTL: '60'})
    assert response.status == 200
    assert response.headers == {TTL: '60'}
    token = response.body
    ok = get(metadata_api, '/latest/meta-data/instance-id', {TOKEN: token})
    assert (ok.status, ok.body) == (200, VM_ID)
    # Expired.
    clock.now = 1061.0
    expired = get(
        metadata_api, '/latest/meta-data/instance-id', {TOKEN: token}
    )
    assert expired.status == 401


def test_token_of_another_vm(tmpdir):
    metadata_api = imds_api(tmpdir)
    token = put(metadata_api, {TTL: '60'}).body
    metadata_api.locator.vm_id_by_mac.return_value = OTHER_VM
    response = get(metadata_api, '/latest/meta-data/', {TOKEN: token})
    assert response.status == 401


def test_bad_tokens(tmpdir):
    metadata_api = imds_api(tmpdir)
    for token in ('', 'garbage', imds.Tokens().issue(VM_ID, 60)):
        response = get(metadata_api, '/latest/user-data', {TOKEN: token})
        assert response.status == 401, token


@pytest.mark.parametrize('ttl', [None, '0', '21601', 'abc'])
def test_ttl_out_of_range_is_400(tmpdir, ttl):
    metadata_api = imds_api(tmpdir)
    headers = {} if ttl is None else {TTL: ttl}
    assert put(metadata_api, headers).status == 400


def test_forwarded_for_is_403(tmpdir):
    metadata_api = imds_api(tmpdir)
    headers = {TTL: '60', 'X-Forwarded-For': '10.0.0.9'}
    assert put(metadata_api, headers).status == 403


def test_put_unknown_vm(tmpdir):
    metadata_api = imds_api(tmpdir)
    metadata_api.locator.vm_id_by_mac.return_value = None
    assert put(metadata_api, {TTL: '60'}).status == 404


def test_put_other_paths_405(tmpdir):
    metadata_api = imds_api(tmpdir)
    for path in ('/latest/api', '/openstack/latest/user_data', '/'):
        assert put(metadata_api, {TTL: '60'}, path=path).status == 405


def test_optional_without_token(tmpdir):
    metadata_api = imds_api(tmpdir, 'optional')
    assert get(metadata_api, '/latest/meta-data/instance-id').status == 200


def test_required_without_token_is_401(tmpdir):
    metadata_api = imds_api(tmpdir, 'required')
    for path in ('/', '/latest/meta-data/', '/latest/user-data'):
        assert get(metadata_api, path).status == 401, path
    token = put(metadata_api, {TTL: '21600'}).body
    response = get(metadata_api, '/latest/meta-data/', {TOKEN: token})
    assert response.status == 200


def test_required_leaves_openstack_open(tmpdir):
    metadata_api = imds_api(tmpdir, 'required')
    response = get(metadata_api, '/openstack/latest/meta_data.json')
    assert response.status == 200


def test_off(tmpdir):
    metadata_api = imds_api(tmpdir, 'off')
    assert not metadata_api.accepts_put()
    assert put(metadata_api, {TTL: '60'}).status == 405
    # A token header is ignored.
    response = get(metadata_api, '/latest/meta-data/', {TOKEN: 'garbage'})
    assert response.status == 200


# Through the HTTP server.


@pytest.fixture
def srv(tmpdir):
    path = os.path.join(str(tmpdir), 's')
    if len(path) > 100:
        pytest.skip('tmpdir path too long for a unix socket')
    instance = make_server(path, metadata_imdsv2='optional')
    instance.api.locator.vm_id_by_mac.return_value = VM_ID
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    yield instance
    instance.shutdown()
    instance.server_close()


def call(srv, method, path, headers=None, body=None):
    """A request as haproxy forwards it: (status, headers, body)."""
    conn = UnixConnection(srv.server_address)
    all_headers = {
        'X-oVirt-Network-ID': NETWORK_ID,
        'X-oVirt-IP': '10.0.0.5',
        'X-oVirt-Metadata-Key': KEY,
    }
    all_headers.update(headers or {})
    conn.request(method, path, body=body, headers=all_headers)
    response = conn.getresponse()
    data = response.read().decode()
    conn.close()
    return response.status, dict(response.getheaders()), data


def test_server_put_token(srv):
    status, headers, token = call(
        srv, 'PUT', '/latest/api/token', {TTL: '120'}, body=b'x' * 10
    )
    assert status == 200
    assert headers[TTL] == '120'
    assert srv.api.tokens.valid(token, VM_ID)


def test_server_put_body_too_large(srv):
    status, _, _ = call(
        srv, 'PUT', '/latest/api/token', {TTL: '120'}, body=b'x' * 5000
    )
    assert status == 413


def test_server_put_disabled(tmpdir):
    path = os.path.join(str(tmpdir), 's')
    if len(path) > 100:
        pytest.skip('tmpdir path too long for a unix socket')
    instance = make_server(path)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    try:
        status, headers, _ = call(
            instance, 'PUT', '/latest/api/token', {TTL: '120'}
        )
        assert status == 405
        assert headers['Allow'] == 'GET, HEAD'
    finally:
        instance.shutdown()
        instance.server_close()
