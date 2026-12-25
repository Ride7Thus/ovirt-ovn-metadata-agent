"""Phase 4.1: cloud-init parts and dynamic targets in drop-in directories,
targets on unix sockets, "cloud-init" of vendor_data2.json."""

import email
import http.server
import json
import logging
import os
import socketserver
import threading
import time

import pytest

from ovirt_ovn_metadata_agent import config
from ovirt_ovn_metadata_agent import vendordata
from ovirt_ovn_metadata_agent.vendordata import dropin
from ovirt_ovn_metadata_agent.vendordata import dynamic
from ovirt_ovn_metadata_agent.vendordata import static

from .metadata_env import VM_ID
from .metadata_env import Env
from .test_api import CLIENT
from .test_api import body_json
from .test_api import make_api

SCRIPT = '#!/bin/sh\necho hello\n'
CONFIG = '#cloud-config\npackages: [htop]\n'
MD = {'uuid': VM_ID, 'hostname': 'full-vm', 'meta': {}}
V1 = '/openstack/latest/vendor_data.json'
V2 = '/openstack/latest/vendor_data2.json'


def write(directory, name, text, mode=0o644):
    directory.ensure(dir=True)
    path = directory.join(name)
    path.write_binary(text if isinstance(text, bytes) else text.encode())
    path.chmod(mode)
    return path


@pytest.fixture
def dirs(tmpdir):
    """(package directory, administrator directory)."""
    return tmpdir.join('lib'), tmpdir.join('etc')


def parts(package, admin):
    return static.StaticVendorData(str(admin), str(package))


def as_cloud_init(part):
    """The part as cloud-init 22.4 takes it (user_data.convert_string):
    (file name, content type, payload) of a MIME part, else None."""
    data = part.encode()
    if b'mime-version:' not in data[:4096].lower():
        return None
    message = email.message_from_string(data.decode())
    payload = message.get_payload(decode=True)
    charset = message.get_content_charset() or 'utf-8'
    return (
        message.get_filename(),
        message.get_content_type(),
        payload.decode(charset),
    )


def unwrap(part):
    """(file name, payload) of a part named by the agent, else the part."""
    parsed = as_cloud_init(part) if isinstance(part, str) else None
    if parsed is None or parsed[1] != 'text/x-not-multipart':
        return part
    return parsed[0], parsed[2]


def unwrapped(data):
    """data with the parts of its "cloud-init" list unwrapped."""
    result = dict(data)
    value = result.get('cloud-init')
    if isinstance(value, list):
        result['cloud-init'] = [unwrap(part) for part in value]
    return result


def load(data, *args):
    return unwrapped(data.load(*args))


# Drop-in rules.


def test_order_and_override(dirs):
    package, admin = dirs
    write(package, '20-b.sh', '#!/bin/sh\necho b\n')
    write(package, '10-a.yaml', '#cloud-config\na: 1\n')
    write(admin, '15-admin.cfg', '#cloud-config\nadmin: 1\n')
    write(admin, '20-b.sh', '#!/bin/sh\necho admin-b\n')
    assert load(parts(package, admin)) == {
        'cloud-init': [
            ('10-a.yaml', '#cloud-config\na: 1\n'),
            ('15-admin.cfg', '#cloud-config\nadmin: 1\n'),
            ('20-b.sh', '#!/bin/sh\necho admin-b\n'),
        ]
    }


def test_masking(dirs):
    package, admin = dirs
    write(package, '10-a.sh', SCRIPT)
    write(package, '20-b.sh', SCRIPT)
    write(package, '30-c.sh', CONFIG)
    write(admin, '10-a.sh', '')
    admin.join('20-b.sh').mksymlinkto('/dev/null')
    assert load(parts(package, admin)) == {'cloud-init': [('30-c.sh', CONFIG)]}


def test_ignored_names(dirs, caplog):
    package, admin = dirs
    for name in ('.hidden.sh', 'a.sh.rpmnew', 'b.json.example', 'c.txt'):
        write(package, name, SCRIPT)
    package.join('d.sh').ensure(dir=True)
    with caplog.at_level(logging.ERROR):
        assert parts(package, admin).load() == {}
    assert not caplog.records


def test_missing_directories(tmpdir):
    data = static.StaticVendorData(
        str(tmpdir.join('a')), str(tmpdir.join('b'))
    )
    assert data.load('DC', 'C') == {}
    assert static.StaticVendorData(str(tmpdir), None).load() == {}


@pytest.mark.parametrize(
    'content, mode, message',
    [
        ('echo no header\n', 0o644, 'not a cloud-init part'),
        (b'#!/bin/sh\n\xff\n', 0o644, 'utf-8'),
        (SCRIPT, 0o664, 'writable by group or others'),
        (SCRIPT, 0o646, 'writable by group or others'),
        ('#' * (1024 * 1024 + 1), 0o644, 'larger than'),
    ],
)
def test_bad_parts(dirs, caplog, content, mode, message):
    package, admin = dirs
    bad = write(package, '10-bad.sh', content, mode)
    write(package, '20-good.sh', SCRIPT)
    data = parts(package, admin)
    good = {'cloud-init': [('20-good.sh', SCRIPT)]}
    with caplog.at_level(logging.ERROR):
        assert load(data) == good
        assert load(data) == good
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert str(bad) in caplog.text and message in caplog.text


def test_fixed_file_is_read_again(dirs):
    package, admin = dirs
    path = write(package, '10-a.sh', SCRIPT, 0o666)
    data = parts(package, admin)
    assert data.load() == {}
    path.chmod(0o644)
    assert load(data) == {'cloud-init': [('10-a.sh', SCRIPT)]}
    path.write('#!/bin/sh\necho new\n')
    path.setmtime(path.mtime() + 10)
    assert load(data) == {'cloud-init': [('10-a.sh', '#!/bin/sh\necho new\n')]}


def test_dropins_generic(tmpdir):
    calls = []

    def parse(name, text):
        calls.append(name)
        return text.strip()

    one, two = tmpdir.join('1'), tmpdir.join('2')
    write(one, 'a.x', 'one-a')
    write(two, 'a.x', 'two-a')
    write(two, 'b.x', 'two-b')
    files = dropin.DropIns((str(one), None, str(two)), ('.x',), parse, 'x')
    assert files.load() == [('a.x', 'two-a'), ('b.x', 'two-b')]
    assert files.load() == [('a.x', 'two-a'), ('b.x', 'two-b')]
    # Parsed once per version.
    assert sorted(calls) == ['a.x', 'b.x']


# Parts with the JSON files.


PKG = ('50-pkg.sh', SCRIPT)


@pytest.mark.parametrize(
    'own, expected',
    [
        ('#cloud-config\nown: 1\n', [PKG, '#cloud-config\nown: 1\n']),
        (['#cloud-config\n', SCRIPT], [PKG, '#cloud-config\n', SCRIPT]),
        (None, [PKG]),
    ],
)
def test_parts_before_json(dirs, own, expected):
    package, admin = dirs
    write(package, '50-pkg.sh', SCRIPT)
    data = {'other': {'x': 1}}
    if own is not None:
        data['cloud-init'] = own
    write(admin, 'default.json', json.dumps(data))
    # The "cloud-init" of the JSON files goes as it is.
    assert load(parts(package, admin)) == {
        'other': {'x': 1},
        'cloud-init': expected,
    }


# Named parts: cloud-init writes the scripts of vendor_data and
# vendor_data2 to one directory, unnamed parts are part-001... in both.

MIME_PART = (
    'Content-Type: text/x-shellscript\nMIME-Version: 1.0\n'
    'Content-Disposition: attachment; filename="own.sh"\n\n#!/bin/sh\n'
)


@pytest.mark.parametrize(
    'text, transfer',
    [
        (SCRIPT, '7bit'),
        (CONFIG, '7bit'),
        ('#!/bin/sh\necho "Привет, 世界"\n', 'base64'),
        ('#cloud-config\nfinal_message: "From x"\n\nFrom y\n', '7bit'),
    ],
)
def test_named_part(text, transfer):
    part = vendordata.named_part('50-a.sh', text)
    assert as_cloud_init(part) == ('50-a.sh', 'text/x-not-multipart', text)
    message = email.message_from_string(part)
    assert message['Content-Transfer-Encoding'] == transfer
    if transfer == '7bit':
        # Readable in cloud-init query vendordata.
        assert part.endswith('\n\n' + text)


@pytest.mark.parametrize(
    'part', [MIME_PART, MIME_PART.lower(), {'a': 1}, None, '#!/bin/sh\n\ud800']
)
def test_named_part_as_is(part):
    assert vendordata.named_part('x', part) == part


def test_named_parts():
    assert vendordata.named_parts('mon', None) == []
    assert [unwrap(p) for p in vendordata.named_parts('mon', SCRIPT)] == [
        ('mon-1', SCRIPT)
    ]
    named = vendordata.named_parts('mon', [CONFIG, MIME_PART, SCRIPT])
    assert [unwrap(p) for p in named] == [
        ('mon-1', CONFIG),
        MIME_PART,
        ('mon-3', SCRIPT),
    ]


def test_mime_dropin_as_is(dirs):
    package, admin = dirs
    write(package, '50-own.part', MIME_PART)
    assert parts(package, admin).load() == {'cloud-init': [MIME_PART]}


# Target files.


def targets_of(tmpdir, configured=(), **kwargs):
    return dynamic.DynamicVendorData(
        configured,
        timeout=5,
        ca_file='/etc/ca.pem',
        directories=(str(tmpdir.join('lib')), str(tmpdir.join('etc'))),
        **kwargs
    )


def test_target_files(tmpdir):
    lib, etc = tmpdir.join('lib'), tmpdir.join('etc')
    write(lib, 'mon.conf', '[TARGET]\nurl=unix:/run/mon/vd.sock\n')
    write(
        lib,
        'cmdb.conf',
        '[TARGET]\nurl=https://cmdb/v\ntimeout=9\nca-file=/etc/cmdb.pem\n',
    )
    write(lib, 'gone.conf', '[TARGET]\nurl=http://gone/\n')
    write(etc, 'gone.conf', '')
    write(etc, 'mon.conf', '[TARGET]\nurl=unix:/run/other.sock\n')
    data = targets_of(tmpdir, (('cfg', 'http://cfg/'),))
    assert data.targets() == (
        dynamic.Target('cfg', 'http://cfg/', 5, '/etc/ca.pem'),
        dynamic.Target('cmdb', 'https://cmdb/v', 9, '/etc/cmdb.pem'),
        dynamic.Target('mon', 'unix:/run/other.sock', 5, '/etc/ca.pem'),
    )


@pytest.mark.parametrize(
    'name, text, message',
    [
        ('static.conf', '[TARGET]\nurl=http://a/\n', 'reserved'),
        ('cloud-init.conf', '[TARGET]\nurl=http://a/\n', 'reserved'),
        ('cfg.conf', '[TARGET]\nurl=http://a/\n', 'dynamic-targets'),
        ('a.conf', 'url=http://a/\n', 'section'),
        ('a.conf', '[OTHER]\nurl=http://a/\n', 'no [TARGET] section'),
        ('a.conf', '[TARGET]\nurl=ftp://a/\n', 'unix:/<socket>'),
        ('a.conf', '[TARGET]\nurl=unix:run.sock\n', 'unix:/<socket>'),
        ('a.conf', '[TARGET]\n', 'unix:/<socket>'),
        ('a.conf', '[TARGET]\nurl=http://a/\ntimeout=x\n', 'invalid'),
        ('a.conf', '[TARGET]\nurl=http://a/\ntimeout=0\n', 'positive'),
        ('a.conf', '[TARGET]\nurl=http://a/\nca-file=ca.pem\n', 'absolute'),
        ('a.conf', '[TARGET]\nurl=http://a/\nca_file=/c\n', 'unknown'),
    ],
)
def test_bad_target_files(tmpdir, caplog, name, text, message):
    path = write(tmpdir.join('etc'), name, text)
    data = targets_of(tmpdir, (('cfg', 'http://cfg/'),))
    with caplog.at_level(logging.ERROR):
        assert [t.name for t in data.targets()] == ['cfg']
    assert str(path) in caplog.text
    assert message in caplog.text


def test_target_added_without_restart(tmpdir):
    post = FakePost({'unix:/run/a.sock': b'{"a": 1}'})
    data = targets_of(tmpdir, post=post)
    assert not data.has_targets()
    assert data.load(VM_ID, MD, None) == {}
    write(tmpdir.join('lib'), 'a.conf', '[TARGET]\nurl=unix:/run/a.sock\n')
    assert data.has_targets()
    assert data.load(VM_ID, MD, None) == {'a': {'a': 1}}
    assert post.calls == [('unix:/run/a.sock', 5, None)]


class FakePost(object):
    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def __call__(self, url, body, timeout, context):
        self.calls.append((url, timeout, context))
        return self.answers[url]


# Unix socket targets.


class UnixHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers['Content-Length'])
        self.server.requests.append(
            (self.path, json.loads(self.rfile.read(length)))
        )
        status, body = self.server.answer
        if status == 'slow':
            time.sleep(1.5)
            status = 200
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


@pytest.fixture
def unix_target(tmpdir):
    path = str(tmpdir.join('t.sock'))
    if len(path) > 100:
        pytest.skip('tmpdir path too long for a unix socket')
    srv = UnixServer(path, UnixHandler)
    srv.requests = []
    srv.answer = (200, b'{"ok": true}')
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield path, srv
    srv.shutdown()
    srv.server_close()


def test_unix_post(unix_target):
    path, srv = unix_target
    body = json.dumps({'instance-id': VM_ID}).encode()
    assert dynamic.http_post('unix:' + path, body, 2, None) == (
        b'{"ok": true}'
    )
    assert srv.requests == [('/', {'instance-id': VM_ID})]


@pytest.mark.parametrize(
    'answer, message',
    [((500, b'{}'), 'HTTP 500'), (('slow', b'{}'), 'timed out')],
)
def test_unix_post_errors(unix_target, answer, message):
    path, srv = unix_target
    srv.answer = answer
    with pytest.raises(dynamic.TargetError) as e:
        dynamic.http_post('unix:' + path, b'{}', 1, None)
    assert message in str(e.value)


def test_unix_post_no_socket(tmpdir):
    with pytest.raises(dynamic.TargetError):
        dynamic.http_post('unix:' + str(tmpdir.join('no')), b'{}', 1, None)


def test_unix_target_through_dynamic(tmpdir, unix_target, caplog):
    path, _ = unix_target
    write(tmpdir.join('lib'), 'mon.conf', '[TARGET]\nurl=unix:%s\n' % path)
    write(
        tmpdir.join('lib'),
        'dead.conf',
        '[TARGET]\nurl=unix:%s\n' % tmpdir.join('dead.sock'),
    )
    data = targets_of(tmpdir)
    with caplog.at_level(logging.WARNING):
        assert data.load(VM_ID, MD, None) == {'mon': {'ok': True}}
    assert 'dead' in caplog.text


def test_redact_unix():
    assert dynamic.redact('unix:/run/a.sock') == 'unix:/run/a.sock'


# API.


@pytest.fixture
def env(tmpdir):
    result = Env(tmpdir)
    result.start()
    return result


def lib(env, *parts_):
    return env.tmpdir.join('lib', *parts_)


def test_api_parts(env):
    write(lib(env, 'vendor-data.d'), '50-mon.sh', SCRIPT)
    write(env.tmpdir.join('vendor-data.d'), 'default.json', '{"a": 1}')
    expected = {'a': 1, 'cloud-init': [('50-mon.sh', SCRIPT)]}
    v1 = body_json(make_api(env).handle(V1, CLIENT))
    assert unwrapped(v1) == expected
    v2 = body_json(make_api(env).handle(V2, CLIENT))
    assert v2 == {'static': v1}


def test_api_parts_need_no_engine(env):
    write(lib(env, 'vendor-data.d'), '50-mon.sh', SCRIPT)
    env.rest.down = True
    env.start(with_payload=False)
    assert unwrapped(body_json(make_api(env).handle(V1, CLIENT))) == {
        'cloud-init': [('50-mon.sh', SCRIPT)]
    }
    assert env.rest.calls == 0


def test_api_cloud_init_of_answers(env):
    targets = lib(env, 'vendor-targets.d')
    write(targets, 'b.conf', '[TARGET]\nurl=unix:/run/b.sock\n')
    write(targets, 'a.conf', '[TARGET]\nurl=unix:/run/a.sock\n')
    write(targets, 'c.conf', '[TARGET]\nurl=unix:/run/c.sock\n')
    metadata_api = make_api(env)
    post = FakePost(
        {
            'unix:/run/a.sock': b'{"cloud-init": "#cloud-config\\na: 1\\n"}',
            'unix:/run/b.sock': json.dumps(
                {'cloud-init': [SCRIPT, CONFIG], 'id': 7}
            ).encode(),
            'unix:/run/c.sock': b'{"id": 8}',
        }
    )
    metadata_api.dynamic_vendor._post = post  # pylint: disable=W0212
    # The answers as they are, their parts named <target>-<n>.
    assert unwrapped(body_json(metadata_api.handle(V2, CLIENT))) == {
        'a': {'cloud-init': '#cloud-config\na: 1\n'},
        'b': {'cloud-init': [SCRIPT, CONFIG], 'id': 7},
        'c': {'id': 8},
        'cloud-init': [
            ('a-1', '#cloud-config\na: 1\n'),
            ('b-1', SCRIPT),
            ('b-2', CONFIG),
        ],
    }
    # vendor_data.json stays static.
    assert body_json(metadata_api.handle(V1, CLIENT)) == {}


def test_api_scripts_of_both_files_differ(env):
    """Seen with cloud-init 22.4: it wrote the script of vendor_data2 over
    the script of vendor_data (both were scripts/vendor/part-001)."""
    write(lib(env, 'vendor-data.d'), '50-pkg.sh', SCRIPT)
    write(lib(env, 'vendor-targets.d'), 'mon.conf', '[TARGET]\nurl=unix:/s\n')
    metadata_api = make_api(env)
    answer = json.dumps({'cloud-init': SCRIPT}).encode()
    metadata_api.dynamic_vendor._post = FakePost(  # pylint: disable=W0212
        {'unix:/s': answer}
    )
    names = []
    for path in (V1, V2):
        part = body_json(metadata_api.handle(path, CLIENT))['cloud-init'][0]
        names.append(as_cloud_init(part)[0])
    assert names == ['50-pkg.sh', 'mon-1']


def test_api_empty_directories(env):
    for name in ('vendor-data.d', 'vendor-targets.d'):
        env.tmpdir.join(name).ensure(dir=True)
        lib(env, name).ensure(dir=True)
    assert body_json(make_api(env).handle(V1, CLIENT)) == {}
    assert body_json(make_api(env).handle(V2, CLIENT)) == {}


def test_host_directories_by_default():
    cfg = config.load([])
    assert cfg.vendordata.package_static_dir == (
        '/usr/lib/ovirt-ovn-metadata-agent/vendor-data.d'
    )
    assert cfg.vendordata.targets_dir == (
        '/etc/ovirt-ovn-metadata-agent/vendor-targets.d'
    )
    assert cfg.vendordata.package_targets_dir == (
        '/usr/lib/ovirt-ovn-metadata-agent/vendor-targets.d'
    )
    assert os.path.isabs(cfg.vendordata.static_dir)
