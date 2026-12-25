"""meta of meta_data.json from the VM's custom properties and tags
([METADATA] meta-sources), and how they are read from the engine."""

import logging
from unittest import mock

import pytest
from ovirtsdk4 import types

from ovirt_ovn_metadata_agent.datasource import model
from ovirt_ovn_metadata_agent.datasource import rest
from ovirt_ovn_metadata_agent.render import openstack

from . import engine_fixtures as fx
from .metadata_env import Env
from .test_api import body_json
from .test_api import get
from .test_engine import make_client
from .test_engine import password_file  # noqa: F401 pylint: disable=W0611

ENGINE_META = {'dsmode': 'local', 'essential': 'false', 'role': 'server'}


def vm_with(**fields):
    return fx.vm_data('full')._replace(**fields)


def as_text(body):
    return body.decode() if isinstance(body, bytes) else body


def test_vm_meta_sources():
    vm = vm_with(
        custom_properties=(('sap_agent', 'true'), ('num', 5)),
        tags=('web', 'db', 'Prod'),
    )
    assert openstack.vm_meta(vm, ()) == {}
    assert openstack.vm_meta(vm, ('custom-properties',)) == {
        'sap_agent': 'true',
        'num': '5',
    }
    assert openstack.vm_meta(vm, ('tags',)) == {'ovirt-tags': 'Prod,db,web'}
    assert openstack.vm_meta(None, ('tags', 'custom-properties')) == {}
    assert openstack.vm_meta(vm._replace(tags=None), ('tags',)) == {}
    assert openstack.vm_meta(vm._replace(tags=()), ('tags',)) == {}


def test_vm_meta_json_fields_in_order():
    vm = vm_with(
        custom_properties=(('team', 'prop'), ('a', '1')),
        tags=('web',),
        json_meta={
            'description': (('team', 'desc'), ('b', '2')),
            'comment': (('team', 'comment'), ('ovirt-tags', 'c')),
        },
    )
    sources = ('custom-properties', 'description', 'comment', 'tags')
    assert openstack.vm_meta(vm, sources) == {
        'team': 'comment',
        'a': '1',
        'b': '2',
        'ovirt-tags': 'web',
    }
    reversed_meta = openstack.vm_meta(vm, ('comment', 'custom-properties'))
    assert reversed_meta['team'] == 'prop'
    assert openstack.vm_meta(vm, ('description',)) == {
        'team': 'desc',
        'b': '2',
    }
    assert openstack.vm_meta(vm._replace(json_meta=None), sources) == {
        'team': 'prop',
        'a': '1',
        'ovirt-tags': 'web',
    }


RESERVED = 'aws:'


@pytest.mark.parametrize(
    'text, pairs, problem',
    [
        (None, (), None),
        ('', (), None),
        ('Web server of team X', (), None),
        (
            '  {"team": "web", "env": "prod"}',
            (('team', 'web'), ('env', 'prod')),
            None,
        ),
        ('{}', (), None),
        ('{"team": "web"', (), 'not a JSON object'),
        ('{"a": "1"} trailing', (), 'not a JSON object'),
        (
            '{"a": "1", "n": 5, "b": true, "o": {}, "z": null}',
            (('a', '1'),),
            "'b', 'n', 'o', 'z'",
        ),
        (
            '{"": "x", "AWS:x": "y", "aws:asg": "g", "awsx": "ok"}',
            (('awsx', 'ok'),),
            "reserved aws:): '', 'AWS:x', 'aws:asg'",
        ),
        ('{"k": "%s"}' % ('x' * 10**6), (('k', 'x' * 10**6),), None),
        ('{"имя": "значение"}', (('имя', 'значение'),), None),
        ('{"a": ' * 30000 + '1' + '}' * 30000, (), 'not a JSON object'),
        (12, (), None),
    ],
)
def test_json_pairs(text, pairs, problem):
    got_pairs, got_problem = model.json_pairs(text, RESERVED)
    assert got_pairs == pairs
    if problem is None:
        assert got_problem is None
    else:
        assert problem in got_problem


def test_engine_keys_not_overridden():
    vm = vm_with(
        custom_properties=(('role', 'db'), ('dsmode', 'net'), ('x', 'y'))
    )
    md = openstack.meta_data(
        {'meta': dict(ENGINE_META)},
        'uuid',
        vm,
        meta_sources=('custom-properties',),
    )
    assert md['meta'] == dict(ENGINE_META, x='y')


def test_api_meta_data(tmpdir):
    env = Env(tmpdir, metadata_meta_sources=('custom-properties', 'tags'))
    env.rest.vm = env.rest.vm._replace(
        custom_properties=(('sap_agent', 'true'),), tags=('b', 'a')
    )
    env.start()
    md = body_json(get(env, '/openstack/latest/meta_data.json'))
    assert md['meta'] == dict(
        ENGINE_META, sap_agent='true', **{'ovirt-tags': 'a,b'}
    )


def test_api_meta_and_ec2_tags_from_description(tmpdir):
    env = Env(
        tmpdir,
        metadata_meta_sources=('tags', 'description'),
        metadata_ec2_instance_tags=True,
    )
    env.rest.vm = env.rest.vm._replace(
        tags=('a',),
        json_meta={'description': (('team', 'web'), ('cost/center', '7'))},
    )
    env.start()
    md = body_json(get(env, '/openstack/latest/meta_data.json'))
    assert md['meta'] == dict(
        ENGINE_META, team='web', **{'ovirt-tags': 'a', 'cost/center': '7'}
    )
    # EC2 tags: the VM's pairs only; a key that is not a single path
    # element is left out.
    listing = get(env, '/latest/meta-data/tags/instance/').body
    assert sorted(as_text(listing).split('\n')) == ['ovirt-tags', 'team']
    assert as_text(get(env, '/latest/meta-data/tags/instance/team').body) == (
        'web'
    )


def test_api_meta_off_by_default(tmpdir):
    env = Env(tmpdir)
    env.rest.vm = env.rest.vm._replace(
        custom_properties=(('sap_agent', 'true'),), tags=('a',)
    )
    env.start()
    md = body_json(get(env, '/openstack/latest/meta_data.json'))
    assert md['meta'] == ENGINE_META


# Reading from the engine.


def test_vm_data_custom_properties_and_instance_type():
    vm = fx.sdk_vm('full')
    vm.custom_properties = [
        types.CustomProperty(name='sap_agent', value='true'),
        types.CustomProperty(name='empty', value=None),
        types.CustomProperty(name=None, value='x'),
    ]
    data = rest.vm_data(vm, instance_type='Large', tags=['t'])
    assert data.custom_properties == (('sap_agent', 'true'), ('empty', ''))
    assert data.instance_type == 'Large'
    assert data.tags == ('t',)
    plain = fx.vm_data('full')
    assert (plain.custom_properties, plain.instance_type, plain.tags) == (
        (),
        None,
        None,
    )


def engine_with(vm):
    engine = mock.Mock()
    engine.vm.return_value = vm
    engine.cluster.return_value = types.Cluster(
        name='C', data_center=types.DataCenter(id='dc-1')
    )
    engine.datacenter.return_value = types.DataCenter(name='DC')
    engine.vm_tags.return_value = ['web']
    engine.instance_type.return_value = types.InstanceType(name='Large')
    return engine


def test_rest_source_tags_only_when_asked():
    vm = fx.sdk_vm('full')
    engine = engine_with(vm)
    assert rest.RestSource(engine, 30).get(vm.id).tags is None
    engine.vm_tags.assert_not_called()
    data = rest.RestSource(engine, 30, read_tags=True).get(vm.id)
    assert data.tags == ('web',)
    engine.vm_tags.assert_called_once_with(vm.id)


def test_rest_source_json_fields(caplog):
    vm = fx.sdk_vm('full')
    vm.description = '{"team": "web", "n": 1}'
    vm.comment = 'free text'
    engine = engine_with(vm)
    plain = rest.RestSource(engine, 30).get(vm.id)
    assert plain.json_meta is None
    assert (plain.description, plain.comment) == (vm.description, 'free text')
    source = rest.RestSource(engine, 0, json_fields=('description', 'comment'))
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            source.invalidate(vm.id)
            data = source.get(vm.id)
    assert data.json_meta == {
        'description': (('team', 'web'),),
        'comment': (),
    }
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert vm.id in caplog.text and "description" in caplog.text
    assert "'n'" in caplog.text
    # A new text is a new problem.
    vm.description = '{"team": '
    source.invalidate(vm.id)
    with caplog.at_level(logging.WARNING):
        assert source.get(vm.id).json_meta['description'] == ()
    assert 'not a JSON object' in caplog.text


def test_rest_source_field_never_fails_the_vm(monkeypatch, caplog):
    def broken(*args):
        raise TypeError('boom')

    vm = fx.sdk_vm('full')
    vm.comment = '{"a": "1"}'
    monkeypatch.setattr(model, 'json_pairs', broken)
    source = rest.RestSource(engine_with(vm), 30, json_fields=('comment',))
    with caplog.at_level(logging.WARNING):
        data = source.get(vm.id)
    assert data.json_meta == {'comment': ()}
    assert data.vm_id == vm.id and data.custom_script
    assert 'boom' in caplog.text


def test_api_ignored_field_changes_nothing_else(tmpdir):
    """An ignored field (no pairs, see RestSource) leaves every answer as
    it is without the option."""
    paths = (
        '/openstack/latest/user_data',
        '/latest/meta-data/instance-id',
        '/latest/meta-data/tags/instance/',
        '/latest/meta-data/tags/instance/ovirt-tags',
        '/latest/user-data',
    )
    answers = []
    for name, sources, json_meta in (
        ('off', ('tags',), None),
        ('on', ('tags', 'description'), {'description': ()}),
    ):
        env = Env(
            tmpdir.mkdir(name),
            metadata_meta_sources=sources,
            metadata_ec2_instance_tags=True,
        )
        env.rest.vm = env.rest.vm._replace(
            tags=('a',), description='{"team": ', json_meta=json_meta
        )
        env.start()
        md = body_json(get(env, '/openstack/latest/meta_data.json'))
        answers.append(
            [md['meta'], md['uuid']]
            + [(r.status, r.body) for r in (get(env, p) for p in paths)]
        )
    assert answers[0] == answers[1]
    assert answers[0][2][0] == 200


def test_rest_source_logged_set_bounded(monkeypatch):
    monkeypatch.setattr(rest, 'LOGGED_MAX', 2)
    source = rest.RestSource(mock.Mock(), 30, json_fields=('comment',))
    for number in range(5):
        source._warn_once(  # pylint: disable=W0212
            'vm', 'comment', '{%d' % number, 'bad'
        )
    assert len(source._logged) <= 2  # pylint: disable=W0212


def test_rest_source_instance_type_cached():
    vm = fx.sdk_vm('full')
    vm.instance_type = types.InstanceType(id='it-1')
    engine = engine_with(vm)
    source = rest.RestSource(engine, 30)
    assert source.get(vm.id).instance_type == 'Large'
    source.invalidate(vm.id)
    assert source.get(vm.id).instance_type == 'Large'
    engine.instance_type.assert_called_once_with('it-1')


def test_client_tags_and_instance_type(password_file):  # noqa: F811
    client, made, _ = make_client(password_file)
    client.call('init', lambda s: None)
    system = made[0].system
    tags_service = (
        system.vms_service.return_value.vm_service.return_value.tags_service
    )
    tags_service.return_value.list.return_value = [
        types.Tag(name='a'),
        types.Tag(name=None),
        types.Tag(name='b'),
    ]
    assert client.vm_tags('vm-1') == ['a', 'b']
    system.vms_service.return_value.vm_service.assert_called_with('vm-1')

    it_service = system.instance_types_service.return_value
    it_service.instance_type_service.return_value.get.return_value = (
        types.InstanceType(name='Large')
    )
    assert client.instance_type('it-1').name == 'Large'
    it_service.instance_type_service.assert_called_with('it-1')
