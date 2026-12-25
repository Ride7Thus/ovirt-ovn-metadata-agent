"""EC2 meta-data of phase 4: the keys of Nova by EC2 version, the instance
type and the instance tags."""

import pytest

from ovirt_ovn_metadata_agent.render import ec2

from .metadata_env import VM_ID
from .metadata_env import Env
from .test_api import get

BASE = [
    'ami-id',
    'ami-launch-index',
    'ami-manifest-path',
    'hostname',
    'instance-id',
    'local-ipv4',
    'public-keys/',
    'reservation-id',
    'security-groups',
]
V2007_08_29 = BASE + ['instance-type', 'local-hostname', 'public-hostname']
V2009_04_04 = V2007_08_29 + [
    'block-device-mapping/',
    'instance-action',
    'placement/',
]


@pytest.fixture
def env(tmpdir):
    result = Env(tmpdir)
    result.start()
    return result


def listing(env, version):
    response = get(env, '/%s/meta-data/' % version)
    assert response.status == 200, response
    return response.body.split('\n')


@pytest.mark.parametrize(
    'version, keys',
    [
        ('1.0', BASE),
        ('2007-01-19', BASE + ['local-hostname', 'public-hostname']),
        ('2007-08-29', V2007_08_29),
        ('2008-09-01', V2009_04_04),
        ('2009-04-04', V2009_04_04),
        ('latest', V2009_04_04),
    ],
)
def test_keys_by_version(env, version, keys):
    assert listing(env, version) == sorted(keys)


def test_keys_of_older_versions_are_404(env):
    assert get(env, '/1.0/meta-data/instance-type').status == 404
    assert get(env, '/1.0/meta-data/placement/').status == 404
    assert get(env, '/2007-08-29/meta-data/instance-type').body == 'custom'
    assert get(env, '/1.0/meta-data/instance-id').body == VM_ID


def test_new_keys(env):
    def value(name):
        response = get(env, '/latest/meta-data/' + name)
        assert response.status == 200, name
        return response.body

    assert value('ami-manifest-path') == 'none'
    assert value('public-hostname') == 'full-vm'
    assert value('instance-action') == 'none'
    assert value('block-device-mapping/') == 'ami\nroot'
    assert value('block-device-mapping/ami') == 'vda'
    assert value('block-device-mapping/root') == '/dev/vda'
    assert value('instance-type') == 'custom'
    # No public addresses.
    assert get(env, '/latest/meta-data/public-ipv4').status == 404


def test_instance_type(env):
    env.rest.vm = env.rest.vm._replace(instance_type='Large')
    assert get(env, '/latest/meta-data/instance-type').body == 'Large'


def tagged_env(tmpdir, **cfg):
    env = Env(tmpdir, **cfg)
    env.rest.vm = env.rest.vm._replace(
        custom_properties=(('sap_agent', 'true'), ('a/b', 'x')),
        tags=('web', 'prod'),
    )
    env.start()
    return env


def test_instance_tags(tmpdir):
    env = tagged_env(
        tmpdir,
        metadata_ec2_instance_tags=True,
        metadata_meta_sources=('custom-properties', 'tags'),
    )
    assert 'tags/' in listing(env, 'latest')
    assert get(env, '/latest/meta-data/tags/instance/').body == (
        'ovirt-tags\nsap_agent'
    )
    assert get(env, '/latest/meta-data/tags/instance/ovirt-tags').body == (
        'prod,web'
    )
    assert get(env, '/latest/meta-data/tags/instance/sap_agent').body == (
        'true'
    )
    # Tags are not served before 2009-04-04.
    assert 'tags/' not in listing(env, '2008-09-01')


def test_instance_tags_off_by_default(tmpdir):
    env = tagged_env(tmpdir, metadata_meta_sources=('tags',))
    assert 'tags/' not in listing(env, 'latest')
    assert get(env, '/latest/meta-data/tags/instance/').status == 404


def test_instance_tags_follow_meta_sources(tmpdir):
    env = tagged_env(
        tmpdir,
        metadata_ec2_instance_tags=True,
        metadata_meta_sources=('tags',),
    )
    assert get(env, '/latest/meta-data/tags/instance/').body == 'ovirt-tags'
    env = tagged_env(tmpdir.mkdir('none'), metadata_ec2_instance_tags=True)
    assert get(env, '/latest/meta-data/tags/instance/').body == ''


def test_has_key():
    assert ec2.has_key('1.0', 'instance-id')
    assert not ec2.has_key('1.0', 'local-hostname')
    assert ec2.has_key('2007-01-19', 'local-hostname')
    assert ec2.has_key('latest', 'tags')
    assert not ec2.has_key('2008-09-01', 'tags')


def test_instance_tags_drop_path_keys():
    assert ec2.instance_tags({'a/b': '1', '..': '2', 'ok': '3', '': '4'}) == {
        'ok': '3'
    }
