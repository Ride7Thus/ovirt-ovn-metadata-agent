"""vendor_data.json and vendor_data2.json: static files, dynamic targets,
the API."""

import http.server
import json
import logging
import os
import threading
import time

import pytest
import yaml

from ovirt_ovn_metadata_agent import vendordata
from ovirt_ovn_metadata_agent.vendordata import dynamic
from ovirt_ovn_metadata_agent.vendordata import static

from .metadata_env import VM_ID
from .metadata_env import Env
from .test_api import CLIENT
from .test_api import body_json
from .test_api import get
from .test_api import make_api


def write(directory, name, data):
    path = directory.join(name)
    path.write(data if isinstance(data, str) else json.dumps(data))
    return path


def test_example_file(tmpdir):
    example = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
        'etc',
        'vendor-data.d',
        'default.json.example',
    )
    with open(example) as f:
        write(tmpdir, 'default.json', f.read())
    data = static.StaticVendorData(str(tmpdir)).load('DC', 'C')
    config = yaml.safe_load(data['cloud-init'])
    assert data['cloud-init'].startswith('#cloud-config\n')
    assert config['packages'] == ['qemu-guest-agent']


# Merge.


def test_deep_merge():
    base = {'a': {'x': 1, 'y': {'z': 1}}, 'b': [1], 'c': 1}
    update = {'a': {'y': {'w': 2}, 'x': 3}, 'b': [2], 'd': 4}
    assert vendordata.deep_merge(base, update) == {
        'a': {'x': 3, 'y': {'z': 1, 'w': 2}},
        'b': [2],
        'c': 1,
        'd': 4,
    }
    assert base == {'a': {'x': 1, 'y': {'z': 1}}, 'b': [1], 'c': 1}


# Static.


def test_static_missing_or_empty_dir(tmpdir):
    assert static.StaticVendorData(str(tmpdir.join('none'))).load() == {}
    assert static.StaticVendorData(str(tmpdir)).load('DC', 'C') == {}


def test_static_default_datacenter_cluster(tmpdir):
    write(tmpdir, 'default.json', {'cloud-init': 'default', 'a': {'x': 1}})
    write(tmpdir, 'datacenter-DC.json', {'a': {'y': 2}, 'dc': True})
    write(tmpdir, 'cluster-C.json', {'cloud-init': 'cluster', 'a': {'x': 3}})
    write(tmpdir, 'cluster-Other.json', {'other': True})
    data = static.StaticVendorData(str(tmpdir))
    assert data.load('DC', 'C') == {
        'cloud-init': 'cluster',
        'a': {'x': 3, 'y': 2},
        'dc': True,
    }
    assert data.load() == {'cloud-init': 'default', 'a': {'x': 1}}
    assert data.load('DC') == {
        'cloud-init': 'default',
        'a': {'x': 1, 'y': 2},
        'dc': True,
    }


def test_static_broken_json_skipped(tmpdir, caplog):
    write(tmpdir, 'default.json', {'a': 1})
    broken = write(tmpdir, 'datacenter-DC.json', '{"b": ')
    write(tmpdir, 'cluster-C.json', '[1, 2]')
    data = static.StaticVendorData(str(tmpdir))
    with caplog.at_level(logging.ERROR):
        assert data.load('DC', 'C') == {'a': 1}
        assert data.load('DC', 'C') == {'a': 1}
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    # Once per file version.
    assert len(errors) == 2
    assert str(broken) in caplog.text
    # Fixed file is read again.
    broken.write('{"b": 2}')
    broken.setmtime(broken.mtime() + 10)
    assert data.load('DC', 'C') == {'a': 1, 'b': 2}


def test_static_unsafe_names(tmpdir):
    write(tmpdir, 'default.json', {'a': 1})
    write(tmpdir.mkdir('sub'), 'x.json', {'evil': 1})
    data = static.StaticVendorData(str(tmpdir))
    assert data.load('../sub', '.hidden') == {'a': 1}


def test_needs_placement(tmpdir):
    data = static.StaticVendorData(str(tmpdir))
    assert not data.needs_placement()
    write(tmpdir, 'default.json', {})
    assert not data.needs_placement()
    write(tmpdir, 'cluster-C.json', {})
    assert data.needs_placement()
    assert not static.StaticVendorData(str(tmpdir.join('x'))).needs_placement()


# Dynamic.


MD = {
    'uuid': VM_ID,
    'hostname': 'full-vm',
    'meta': {'role': 'server'},
}


class Vm(object):
    datacenter_id = 'dc-id'
    template_id = 'tpl-id'


class FakePost(object):
    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def __call__(self, url, body, timeout, context):
        self.calls.append((url, json.loads(body.decode()), timeout, context))
        answer = self.answers[url]
        if isinstance(answer, Exception):
            raise answer
        return answer


def test_dynamic_request_and_answers(caplog):
    post = FakePost(
        {
            'http://a/': b'{"x": 1}',
            'http://user:pw@b/v': dynamic.TargetError('timed out'),
            'http://c/': b'not json',
            'http://d/': b'[1]',
        }
    )
    targets = (
        ('a', 'http://a/'),
        ('b', 'http://user:pw@b/v'),
        ('c', 'http://c/'),
        ('d', 'http://d/'),
    )
    data = dynamic.DynamicVendorData(targets, timeout=3, post=post)
    with caplog.at_level(logging.WARNING):
        assert data.load(VM_ID, MD, Vm()) == {'a': {'x': 1}}
    assert post.calls[0] == (
        'http://a/',
        {
            'vm-id': VM_ID,
            'instance-id': VM_ID,
            'hostname': 'full-vm',
            'project-id': 'dc-id',
            'image-id': 'tpl-id',
            'metadata': {'role': 'server'},
        },
        3,
        None,
    )
    warnings = caplog.text
    assert 'b (http://b/v)' in warnings and 'pw' not in warnings
    assert 'c (http://c/)' in warnings and 'd (http://d/)' in warnings
    # Cached per VM.
    data.load(VM_ID, MD, Vm())
    assert len(post.calls) == 4


def test_dynamic_without_vm():
    post = FakePost({'http://a/': b'{}'})
    data = dynamic.DynamicVendorData((('a', 'http://a/'),), post=post)
    assert data.load(VM_ID, MD, None) == {'a': {}}
    assert post.calls[0][1]['project-id'] is None


def test_dynamic_none():
    data = dynamic.DynamicVendorData(())
    assert not data.has_targets()
    assert data.load(VM_ID, MD, None) == {}


def test_redact():
    assert dynamic.redact('https://u:p@h:8/x?q=1') == 'https://h:8/x'


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers['Content-Length'])
        self.server.bodies.append(json.loads(self.rfile.read(length)))
        if self.path == '/slow':
            time.sleep(1.5)
        status, body = {
            '/ok': (200, b'{"answer": true}'),
            '/slow': (200, b'{}'),
            '/text': (200, b'hello'),
            '/error': (500, b'{}'),
        }[self.path]
        self.send_response(status)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def target_server():
    srv = http.server.HTTPServer(('127.0.0.1', 0), Handler)
    srv.bodies = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield 'http://127.0.0.1:%d' % srv.server_port, srv
    srv.shutdown()
    srv.server_close()


def test_dynamic_over_http(target_server):
    base, srv = target_server
    targets = tuple(
        (name, base + '/' + name) for name in ('ok', 'slow', 'text', 'error')
    )
    data = dynamic.DynamicVendorData(targets, timeout=1)
    assert data.load(VM_ID, MD, Vm()) == {'ok': {'answer': True}}
    assert srv.bodies[0]['instance-id'] == VM_ID


def test_dynamic_unreachable():
    data = dynamic.DynamicVendorData((('x', 'http://127.0.0.1:9/'),))
    assert data.load(VM_ID, MD, None) == {}


# API.

V1 = '/openstack/latest/vendor_data.json'
V2 = '/openstack/latest/vendor_data2.json'


@pytest.fixture
def env(tmpdir):
    result = Env(tmpdir)
    result.start()
    return result


def vendor_dir(env):
    return env.tmpdir.ensure('vendor-data.d', dir=True)


def test_api_defaults_unchanged(env):
    for name in ('vendor_data.json', 'vendor_data2.json'):
        assert body_json(get(env, '/openstack/latest/' + name)) == {}


def test_api_static(env):
    directory = vendor_dir(env)
    write(directory, 'default.json', {'cloud-init': '#cloud-config\n'})
    write(directory, 'cluster-Cluster.json', {'ntp': 'cluster'})
    write(directory, 'datacenter-DC.json', {'ntp': 'dc', 'dc': 1})
    expected = {'cloud-init': '#cloud-config\n', 'ntp': 'cluster', 'dc': 1}
    assert body_json(get(env, '/openstack/latest/vendor_data.json')) == (
        expected
    )
    assert body_json(get(env, '/openstack/latest/vendor_data2.json')) == {
        'static': expected
    }


def test_api_default_only_needs_no_engine(env):
    write(vendor_dir(env), 'default.json', {'a': 1})
    env.rest.down = True
    env.start(with_payload=False)
    response = get(env, '/openstack/latest/vendor_data.json')
    assert body_json(response) == {'a': 1}
    assert env.rest.calls == 0


def test_api_placement_needs_engine(env):
    write(vendor_dir(env), 'cluster-Cluster.json', {'a': 1})
    env.rest.down = True
    env.start(with_payload=False)
    assert get(env, '/openstack/latest/vendor_data.json').status == 503


def test_api_dynamic(env):
    write(vendor_dir(env), 'default.json', {'a': 1})
    metadata_api = make_api(env)
    post = FakePost({'http://t/': b'{"b": 2}'})
    metadata_api.dynamic_vendor = dynamic.DynamicVendorData(
        (('t', 'http://t/'),), post=post
    )
    response = metadata_api.handle(V2, CLIENT)
    assert body_json(response) == {'static': {'a': 1}, 't': {'b': 2}}
    sent = post.calls[0][1]
    assert sent['instance-id'] == VM_ID
    assert sent['project-id'] == 'dc-id'
    assert sent['metadata'] == {
        'dsmode': 'local',
        'essential': 'false',
        'role': 'server',
    }
    # vendor_data.json does not ask the targets.
    response = metadata_api.handle(V1, CLIENT)
    assert body_json(response) == {'a': 1}
    assert len(post.calls) == 1


def test_api_unknown_vm_with_dynamic(env):
    metadata_api = make_api(env)
    metadata_api.locator.vm_id_by_mac.return_value = None
    metadata_api.dynamic_vendor = dynamic.DynamicVendorData(
        (('t', 'http://t/'),), post=FakePost({})
    )
    assert metadata_api.handle(V2, CLIENT).status == 404
