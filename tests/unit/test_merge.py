import json

import pytest
import yaml

from ovirt_ovn_metadata_agent.datasource import merge

from .metadata_env import VM_ID
from .metadata_env import Env


def view(env):
    return merge.build_vm_view(VM_ID, env.rest, env.payloads, env.vms, env.cfg)


def user(env):
    return yaml.safe_load(view(env).user_data)


def test_rest_only_without_payload(tmpdir):
    env = Env(tmpdir)
    env.start(with_payload=False)
    result = view(env)
    assert result.meta_data['hostname'] == 'full-vm'
    assert result.meta_data['uuid'] == VM_ID
    assert result.meta_data['availability_zone'] == 'Cluster'
    assert result.meta_data['project_id'] == 'dc-id'
    assert 'password' not in user(env)
    assert user(env)['user'] == 'clouduser'
    assert result.vm.name


def test_unknown_start_uses_rest(tmpdir):
    env = Env(tmpdir)
    assert view(env).meta_data['hostname'] == 'full-vm'


def test_merge_adds_password_inside_window(tmpdir):
    env = Env(tmpdir)
    env.start()
    data = user(env)
    assert data['password'] == 'secret'
    assert data['runcmd'] == ['touch /tmp/custom-runcmd']
    assert 'NoCloud' not in view(env).user_data


def test_merge_password_window_closes(tmpdir):
    env = Env(tmpdir, metadata_root_password_window=600)
    env.start()
    env.clock.now += 599
    assert user(env)['password'] == 'secret'
    env.clock.now += 1
    assert 'password' not in user(env)
    assert user(env)['user'] == 'clouduser'


@pytest.mark.parametrize(
    'exposure, age, has_password',
    [('never', 0, False), ('always', 10**6, True)],
)
def test_password_exposure(tmpdir, exposure, age, has_password):
    env = Env(tmpdir, metadata_root_password_exposure=exposure)
    env.start()
    env.clock.now += age
    assert ('password' in user(env)) is has_password


def test_run_once_uses_payload(tmpdir):
    env = Env(tmpdir, scenario='runonce')
    env.start()
    result = view(env)
    assert result.meta_data['hostname'] == 'after-runonce'
    assert result.meta_data['uuid'] == VM_ID
    data = yaml.safe_load(result.user_data)
    assert data['user'] == 'runonce-user'
    assert data['runcmd'] == ['touch /tmp/runonce']
    assert 'NoCloud' not in result.user_data


def test_run_once_payload_password_window(tmpdir):
    env = Env(tmpdir, scenario='runonce')
    env.start()
    env.clock.now += 3600
    assert 'password' not in user(env)


def test_prefer_skips_engine(tmpdir):
    env = Env(tmpdir, metadata_payload_mode='prefer')
    env.start()
    result = view(env)
    assert env.rest.calls == 0
    assert result.vm is None
    assert result.meta_data['hostname'] == 'full-vm'
    assert result.meta_data['availability_zone'] == 'nova'
    assert 'project_id' not in result.meta_data


def test_prefer_without_payload_uses_engine(tmpdir):
    env = Env(tmpdir, metadata_payload_mode='prefer')
    env.start(with_payload=False)
    view(env)
    assert env.rest.calls == 1


def test_off_ignores_payload(tmpdir):
    env = Env(tmpdir, scenario='runonce', metadata_payload_mode='off')
    env.start()
    result = view(env)
    assert result.meta_data['hostname'] == 'before-runonce'
    assert 'password' not in yaml.safe_load(result.user_data)


def test_engine_down_uses_payload(tmpdir):
    env = Env(tmpdir)
    env.start()
    env.rest.down = True
    result = view(env)
    assert result.vm is None
    assert result.meta_data['hostname'] == 'full-vm'
    assert yaml.safe_load(result.user_data)['password'] == 'secret'


def test_engine_down_without_payload(tmpdir):
    env = Env(tmpdir)
    env.start(with_payload=False)
    env.rest.down = True
    with pytest.raises(merge.Unavailable):
        view(env)


def test_first_boot_user_data(tmpdir):
    env = Env(tmpdir, metadata_user_data_mode='first-boot')
    env.start()
    assert view(env).user_data is not None
    env.start(with_payload=False)
    assert view(env).user_data is None
    assert view(env).meta_data['hostname'] == 'full-vm'


def test_instance_id_per_boot(tmpdir):
    env = Env(tmpdir, metadata_instance_id_mode='per-boot')
    first = env.start(with_payload=False)
    assert view(env).meta_data['uuid'] == first.boot_id
    second = env.start(with_payload=False)
    assert second.boot_id != first.boot_id
    assert view(env).meta_data['uuid'] == second.boot_id


def test_network_data_and_files(tmpdir):
    env = Env(tmpdir, scenario='static-eni')
    env.start()
    result = view(env)
    assert result.extra_files['content/0000'].startswith(b'auto eth0')
    assert result.meta_data['network_config']['path'] == (
        '/etc/network/interfaces'
    )
    env = Env(tmpdir.mkdir('o'), scenario='static-openstack')
    env.start()
    assert view(env).network_data['links'][0]['id'] == 'eth0'


def test_ignition_password(tmpdir):
    env = Env(tmpdir, scenario='ignition')
    env.start()
    users = json.loads(view(env).user_data)['passwd']['users']
    assert users[-1]['passwordHash'] == 'secret'
    env.clock.now += 3600
    users = json.loads(view(env).user_data)['passwd']['users']
    assert all('passwordHash' not in u for u in users)
    assert [u['name'] for u in users] == ['core', 'core2']


def test_ignition_payload_password_stripped(tmpdir):
    env = Env(tmpdir, scenario='ignition', metadata_payload_mode='prefer')
    env.start()
    env.clock.now += 3600
    assert 'passwordHash' not in view(env).user_data
