"""[METADATA] user-data-template."""

import logging
import os

import pytest

from ovirt_ovn_metadata_agent.render import RenderError
from ovirt_ovn_metadata_agent.render import cloudinit
from ovirt_ovn_metadata_agent.render import template as template_mod

from . import engine_fixtures as fx
from .metadata_env import Env
from .test_api import get

EXAMPLE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
    'etc',
    'user-data.j2.example',
)
CLOUD_INIT_SCENARIOS = [s for s in fx.PLAIN if s != 'ignition']


def write(tmpdir, text, name='user-data.j2'):
    path = tmpdir.join(name)
    path.write(text)
    return str(path)


@pytest.mark.parametrize('scenario', CLOUD_INIT_SCENARIOS)
@pytest.mark.parametrize('password', [None, 'Secret-1'])
def test_example_reproduces_builtin_render(scenario, password):
    vm = fx.vm_data(scenario)
    builtin = cloudinit.render(vm, password)[1]
    example = template_mod.UserDataTemplate(EXAMPLE).render(
        vm, cloudinit.user_config(vm, password), vm.custom_script, password
    )
    assert example == builtin


@pytest.mark.parametrize('scenario', ['full', 'basic'])
def test_example_through_api(tmpdir, scenario):
    plain = Env(tmpdir.mkdir('plain'), scenario)
    plain.start()
    templated = Env(
        tmpdir.mkdir('templated'),
        scenario,
        metadata_user_data_template=EXAMPLE,
    )
    templated.start()
    for path in ('/openstack/latest/user_data', '/latest/user-data'):
        expected = get(plain, path)
        assert expected.status == 200
        assert get(templated, path) == expected


def test_custom_template(tmpdir):
    path = write(
        tmpdir,
        '#cloud-config\n'
        'hostname: {{ vm.hostname }}\n'
        'dc: {{ vm.datacenter_name }}\n'
        '{% if root_password %}has-password: true{% endif %}\n',
    )
    env = Env(tmpdir, metadata_user_data_template=path)
    env.start()
    body = get(env, '/openstack/latest/user_data').body
    assert body == (
        '#cloud-config\nhostname: full-vm\ndc: DC\nhas-password: true'
    )
    # After the root password window the password is gone.
    env.clock.now += env.cfg.metadata.root_password_window
    body = get(env, '/openstack/latest/user_data').body
    assert 'has-password' not in body


def test_template_changes_are_picked_up(tmpdir):
    path = write(tmpdir, 'one')
    env = Env(tmpdir, metadata_user_data_template=path)
    env.start()
    assert get(env, '/openstack/latest/user_data').body == 'one'
    tmpdir.join('user-data.j2').write('two!')
    assert get(env, '/openstack/latest/user_data').body == 'two!'


def test_empty_output_is_404(tmpdir):
    path = write(tmpdir, '{% if false %}x{% endif %}\n  \n')
    env = Env(tmpdir, metadata_user_data_template=path)
    env.start()
    assert get(env, '/openstack/latest/user_data').status == 404


@pytest.mark.parametrize(
    'text',
    [
        '{{ nothing }}',
        '{{ vm.no_such_field }}',
        '{{ cloud_config.missing }}',
        '{% for %}',
        "{{ ''.__class__ }}",
        '{{ 1 / 0 }}',
    ],
)
def test_errors_are_500(tmpdir, caplog, text):
    path = write(tmpdir, text + ' {{ root_password }}')
    env = Env(tmpdir, metadata_user_data_template=path)
    env.start()
    with caplog.at_level(logging.ERROR):
        assert get(env, '/openstack/latest/user_data').status == 500
        assert get(env, '/latest/user-data').status == 500
    # Only user_data fails.
    assert get(env, '/openstack/latest/meta_data.json').status == 200
    assert get(env, '/latest/meta-data/instance-id').status == 200
    assert path in caplog.text
    assert 'secret' not in caplog.text


def test_missing_template_is_500(tmpdir):
    env = Env(tmpdir, metadata_user_data_template=str(tmpdir.join('none')))
    env.start()
    assert get(env, '/openstack/latest/user_data').status == 500


def test_not_used_for_payload_and_ignition(tmpdir):
    path = write(tmpdir, 'templated')
    runonce = Env(
        tmpdir.mkdir('r'), 'runonce', metadata_user_data_template=path
    )
    runonce.rest.vm = runonce.rest.vm._replace(run_once=True)
    runonce.start()
    body = get(runonce, '/openstack/latest/user_data').body
    assert body.startswith('#cloud-config') and 'runonce' in body
    ignition = Env(
        tmpdir.mkdir('i'), 'ignition', metadata_user_data_template=path
    )
    ignition.start()
    body = get(ignition, '/openstack/latest/user_data').body
    assert body.startswith('{')


def test_first_boot_hides_template_errors(tmpdir):
    path = write(tmpdir, '{{ nothing }}')
    env = Env(
        tmpdir,
        metadata_user_data_template=path,
        metadata_user_data_mode='first-boot',
    )
    env.start(with_payload=False)
    assert get(env, '/openstack/latest/user_data').status == 404


def test_render_error_names_template_only(tmpdir):
    path = write(tmpdir, '{{ vm.nope }}')
    template = template_mod.UserDataTemplate(path)
    vm = fx.vm_data('full')
    with pytest.raises(RenderError) as e:
        template.render(vm, {'password': 'Secret-1'}, '', 'Secret-1')
    assert path in str(e.value)
    assert 'Secret-1' not in str(e.value)
