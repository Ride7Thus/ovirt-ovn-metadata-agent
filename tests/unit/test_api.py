import base64
import datetime
import json
from unittest import mock

import pytest
import yaml

from ovirt_ovn_metadata_agent import constants
from ovirt_ovn_metadata_agent.engine.client import EngineError
from ovirt_ovn_metadata_agent.metadata import api
from ovirt_ovn_metadata_agent.metadata import identity

from .fakes import NETWORK_ID
from .metadata_env import VM_ID
from .metadata_env import Env

MAC = '56:6f:00:00:00:01'
CLIENT = identity.Identity(
    network_id=NETWORK_ID,
    ip='10.0.0.5',
    mac=MAC,
    logical_port='vm1',
    vnic_id='vnic-1',
    port_security=True,
)


def make_api(env, debug=False, today=datetime.date(2030, 1, 1)):
    locator = mock.Mock()
    locator.vm_id_by_mac.return_value = VM_ID
    return api.MetadataApi(
        env.cfg,
        locator,
        env.rest,
        env.payloads,
        env.vms,
        debug=debug,
        today=lambda: today,
    )


@pytest.fixture
def env(tmpdir):
    result = Env(tmpdir)
    result.start()
    return result


def get(env, path, client=CLIENT, **kwargs):
    return make_api(env, **kwargs).handle(path, client)


def body_json(response):
    assert response.status == 200, response
    assert response.content_type == 'application/json'
    return json.loads(response.body)


# OpenStack.


def test_openstack_versions(env):
    response = get(env, '/openstack')
    assert response.status == 200
    assert response.body.split('\n')[-1] == 'latest'
    early = get(env, '/openstack/', today=datetime.date(2013, 1, 1))
    assert early.body == '2012-08-10\nlatest'


def test_openstack_version_listing(env):
    response = get(env, '/openstack/latest')
    assert response.body.split('\n') == list(constants.OPENSTACK_FILES)
    assert 'meta_data.json' in response.body
    assert get(env, '/openstack/2012-08-10/').status == 200


def test_openstack_unknown_version(env):
    assert get(env, '/openstack/2099-01-01/meta_data.json').status == 404
    assert (
        get(
            env,
            '/openstack/2025-04-04/meta_data.json',
            today=datetime.date(2020, 1, 1),
        ).status
        == 404
    )


def test_meta_data(env):
    md = body_json(get(env, '/openstack/latest/meta_data.json'))
    assert md['uuid'] == VM_ID
    assert md['hostname'] == 'full-vm'
    assert len(base64.b64decode(md['random_seed'])) == 512
    assert md['public_keys']['key-0'].startswith('ssh-ed25519 ')
    old = body_json(get(env, '/openstack/2012-08-10/meta_data.json'))
    assert old['uuid'] == VM_ID


def test_user_data(env):
    response = get(env, '/openstack/latest/user_data')
    assert response.status == 200
    assert response.content_type.startswith('text/plain')
    data = yaml.safe_load(response.body)
    assert data['password'] == 'secret'
    assert 'NoCloud' not in response.body


def test_user_data_requires_port_security(tmpdir):
    env = Env(tmpdir, metadata_require_port_security=True)
    env.start()
    assert get(env, '/openstack/latest/user_data').status == 200
    open_port = CLIENT._replace(port_security=False)
    assert get(env, '/openstack/latest/user_data', open_port).status == 404
    assert get(env, '/latest/user-data', open_port).status == 404
    assert get(env, '/openstack/latest/meta_data.json', open_port).status == (
        200
    )


def test_user_data_first_boot(tmpdir):
    env = Env(tmpdir, metadata_user_data_mode='first-boot')
    env.start(with_payload=False)
    assert get(env, '/openstack/latest/user_data').status == 404


def test_network_data(tmpdir):
    env = Env(tmpdir, scenario='static-openstack')
    env.start()
    data = body_json(get(env, '/openstack/latest/network_data.json'))
    assert [n['type'] for n in data['networks']] == ['ipv4', 'ipv4_dhcp']
    plain = Env(tmpdir.mkdir('b'), scenario='basic')
    assert get(plain, '/openstack/latest/network_data.json').status == 404


def test_content(tmpdir):
    env = Env(tmpdir, scenario='static-eni')
    response = get(env, '/openstack/content/0000')
    assert response.status == 200
    assert response.body.startswith(b'auto eth0\n')
    assert get(env, '/openstack/content/0001').status == 404
    assert get(env, '/openstack/content').status == 404


def test_vendor_data(env):
    for name in ('vendor_data.json', 'vendor_data2.json'):
        assert body_json(get(env, '/openstack/latest/' + name)) == {}


def test_unknown_openstack_paths(env):
    for path in (
        '/openstack/latest/password',
        '/openstack/latest/meta_data.json/x',
        '/openstack/latest/../user_data',
    ):
        assert get(env, path).status == 404, path


def test_query_string_ignored(env):
    assert get(env, '/openstack/latest/meta_data.json?x=1').status == 200


def test_unknown_vm(env):
    metadata_api = make_api(env)
    metadata_api.locator.vm_id_by_mac.return_value = None
    for path in (
        '/openstack/latest/meta_data.json',
        '/openstack/latest/user_data',
        '/latest/meta-data/',
        '/latest/user-data',
    ):
        assert metadata_api.handle(path, CLIENT).status == 404, path
    # Listings need no VM.
    assert metadata_api.handle('/openstack/latest', CLIENT).status == 200


def test_engine_down(tmpdir):
    env = Env(tmpdir)
    env.start(with_payload=False)
    env.rest.down = True
    assert get(env, '/openstack/latest/meta_data.json').status == 503
    assert get(env, '/latest/meta-data/instance-id').status == 503
    assert get(env, '/openstack').status == 200


def test_locator_engine_error(env):
    metadata_api = make_api(env)
    metadata_api.locator.vm_id_by_mac.side_effect = EngineError('down')
    response = metadata_api.handle('/openstack/latest/meta_data.json', CLIENT)
    assert response.status == 503


def test_render_error(tmpdir):
    env = Env(tmpdir)
    env.rest.vm = env.rest.vm._replace(is_ignition=True, custom_script='{bad')
    assert get(env, '/openstack/latest/user_data').status == 500


def test_disabled_apis(tmpdir):
    env = Env(tmpdir, metadata_enable_openstack=False)
    assert get(env, '/openstack').status == 404
    assert get(env, '/latest/meta-data/').status == 200
    env = Env(tmpdir.mkdir('x'), metadata_enable_ec2=False)
    assert get(env, '/latest/meta-data/').status == 404
    assert get(env, '/').status == 404
    assert get(env, '/openstack').status == 200


def test_debug_identity(env):
    assert get(env, '/_debug/identity').status == 404
    data = body_json(get(env, '/_debug/identity', debug=True))
    assert data['mac'] == MAC


# EC2.


def test_ec2_versions(env):
    response = get(env, '/')
    assert response.body.split('\n')[0] == '1.0'
    assert response.body.split('\n')[-1] == 'latest'
    assert get(env, '/latest').body == 'meta-data/\nuser-data'
    assert get(env, '/2009-04-04/').status == 200
    assert get(env, '/2030-01-01/meta-data/').status == 404


def test_ec2_meta_data(env):
    listing = get(env, '/latest/meta-data/').body.split('\n')
    assert 'instance-id' in listing and 'public-keys/' in listing
    assert get(env, '/latest/meta-data').body == '\n'.join(listing)
    assert get(env, '/latest/meta-data/instance-id').body == VM_ID
    assert get(env, '/latest/meta-data/local-ipv4').body == '10.0.0.5'
    assert get(env, '/latest/meta-data/hostname').body == 'full-vm'
    assert (
        get(env, '/latest/meta-data/placement/availability-zone').body
        == 'Cluster'
    )
    assert get(env, '/latest/meta-data/public-keys/').body == (
        '0=key-0\n1=key-1'
    )
    key = get(env, '/latest/meta-data/public-keys/0/openssh-key').body
    assert key.startswith('ssh-ed25519 ')
    assert get(env, '/latest/meta-data/instance-id/').status == 404
    assert get(env, '/latest/meta-data/nothing').status == 404


def test_ec2_user_data(env):
    response = get(env, '/latest/user-data')
    assert response.status == 200
    assert yaml.safe_load(response.body)['user'] == 'clouduser'
    assert get(env, '/latest/user-data/x').status == 404
    assert get(env, '/latest/other').status == 404


# Phase 4 options off.


def test_phase4_options_off(tmpdir):
    """With the defaults the new VM data changes nothing but the EC2 keys
    of the newer versions."""
    plain = Env(tmpdir.mkdir('plain'))
    plain.start()
    rich = Env(tmpdir.mkdir('rich'))
    rich.rest.vm = rich.rest.vm._replace(
        custom_properties=(('sap_agent', 'true'),),
        tags=('web',),
        instance_type='Large',
    )
    rich.start()
    assert not make_api(rich).accepts_put()
    meta = body_json(get(rich, '/openstack/latest/meta_data.json'))['meta']
    plain_md = body_json(get(plain, '/openstack/latest/meta_data.json'))
    assert meta == plain_md['meta']
    for path in (
        '/openstack/latest/user_data',
        '/openstack/latest/vendor_data.json',
        '/openstack/latest/vendor_data2.json',
        '/latest/user-data',
        '/latest/meta-data/instance-id',
        '/1.0/meta-data/',
    ):
        assert get(rich, path) == get(plain, path), path
    assert body_json(get(rich, '/openstack/latest/vendor_data2.json')) == {}
    assert 'tags/' not in get(rich, '/latest/meta-data/').body
    put = make_api(rich).handle('/latest/api/token', CLIENT, method='PUT')
    assert put.status == 405
