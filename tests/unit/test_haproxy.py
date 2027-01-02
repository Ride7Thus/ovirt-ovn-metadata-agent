import grp
import os
from unittest import mock

import pytest

from ovirt_ovn_metadata_agent.haproxy import keys
from ovirt_ovn_metadata_agent.haproxy import manager as haproxy

from .fakes import NETWORK_ID
from .fakes import NETWORK_ID2
from .fakes import FakeNetlink
from .fakes import make_config
from .fakes import metadata_port

KEY = 'k' * 43


@pytest.fixture
def cfg(tmpdir):
    return make_config(tmpdir, haproxy_group=grp.getgrgid(os.getgid()).gr_name)


@pytest.fixture
def nl():
    return FakeNetlink()


@pytest.fixture
def manager(cfg, nl):
    return haproxy.HaproxyManager(cfg, keys.KeyStore(), nl=nl)


def test_render(manager, cfg):
    text = manager.render(NETWORK_ID, KEY)
    state = cfg.default.state_dir
    for name in haproxy.HEADERS:
        assert 'http-request  del-header %s\n' % name in text
        assert 'http-response del-header %s\n' % name in text
    assert 'set-header X-oVirt-Network-ID   %s\n' % NETWORK_ID in text
    assert 'set-header X-oVirt-IP           %[src]\n' in text
    assert 'set-header X-oVirt-Metadata-Key %s\n' % KEY in text
    assert 'pidfile     %s/%s.pid\n' % (state, NETWORK_ID) in text
    assert 'server agent %s/metadata.sock\n' % state in text
    assert 'log-tag     haproxy-ovn-metadata-%s\n' % NETWORK_ID in text
    assert 'user        ovirt-ovn-metadata\n' in text
    assert 'bind 169.254.169.254:80\n' in text
    assert 'stick-table' not in text
    assert 'deny_status' not in text
    assert keys.key_from_config(text) == KEY


def test_render_dels_before_sets(manager):
    lines = manager.render(NETWORK_ID, KEY).splitlines()
    last_del = max(
        i for i, x in enumerate(lines) if 'request  del-header' in x
    )
    first_set = min(i for i, x in enumerate(lines) if 'set-header' in x)
    assert last_del < first_set


def test_default_template_is_a_file():
    assert os.path.isfile(haproxy.DEFAULT_TEMPLATE)
    assert haproxy.load_template() == open(haproxy.DEFAULT_TEMPLATE).read()


def test_custom_template(cfg, tmpdir):
    text = haproxy.load_template().replace('maxconn     1024', 'maxconn 77')
    path = tmpdir.join('custom.j2')
    path.write(text)
    cfg.haproxy.template = str(path)
    rendered = haproxy.HaproxyManager(cfg, keys.KeyStore()).render(
        NETWORK_ID, KEY
    )
    assert 'maxconn 77\n' in rendered
    assert keys.key_from_config(rendered) == KEY


def test_custom_template_reread_each_time(cfg, tmpdir):
    path = tmpdir.join('custom.j2')
    path.write(haproxy.load_template())
    cfg.haproxy.template = str(path)
    manager = haproxy.HaproxyManager(cfg, keys.KeyStore())
    assert 'nbthread    2' in manager.render(NETWORK_ID, KEY)
    path.write(haproxy.load_template().replace('nbthread    2', 'nbthread 4'))
    assert 'nbthread 4' in manager.render(NETWORK_ID, KEY)


def render_with(template):
    return haproxy.render(
        NETWORK_ID, KEY, '/s', '/p', 'u', 'g', template=template
    )


@pytest.mark.parametrize(
    'line',
    [
        '    http-request  del-header X-oVirt-IP\n',
        '    http-response del-header X-oVirt-Metadata-Key\n',
        '    http-request  set-header X-oVirt-IP           %[src]\n',
        '    http-request  set-header X-oVirt-Metadata-Key {{ key }}\n',
    ],
)
def test_template_without_required_line(line):
    template = haproxy.load_template()
    assert line in template
    with pytest.raises(haproxy.TemplateError) as e:
        render_with(template.replace(line, ''))
    assert KEY not in str(e.value)


def test_template_sets_before_dels():
    template = haproxy.load_template()
    line = '    http-request  del-header X-oVirt-IP\n'
    template = template.replace(line, '').replace(
        '    http-response del-header X-oVirt-Network-ID\n',
        line + '    http-response del-header X-oVirt-Network-ID\n',
    )
    with pytest.raises(haproxy.TemplateError):
        render_with(template)


@pytest.mark.parametrize('template', ['{% if %}', 'x {{ no_such_variable }}'])
def test_invalid_template(template):
    with pytest.raises(haproxy.TemplateError):
        render_with(template)


def test_missing_template_file(cfg, tmpdir):
    cfg.haproxy.template = str(tmpdir.join('nope.j2'))
    with pytest.raises(haproxy.TemplateError):
        haproxy.HaproxyManager(cfg, keys.KeyStore()).render(NETWORK_ID, KEY)


def test_render_rate_limit(cfg):
    cfg.haproxy.rate_limit = True
    cfg.haproxy.base_window_duration = 20
    cfg.haproxy.base_query_rate_limit = 5
    cfg.haproxy.burst_window_duration = 2
    cfg.haproxy.burst_query_rate_limit = 3
    text = haproxy.HaproxyManager(cfg, keys.KeyStore()).render(NETWORK_ID, KEY)
    assert (
        'stick-table type ip size 10k expire 20s store http_req_rate(20s)'
        in text
    )
    assert (
        'stick-table type ip size 10k expire 2s store http_req_rate(2s)'
        in text
    )
    assert 'http-request track-sc0 src table base_rate_limiter' in text
    assert (
        'http-request deny deny_status 429 '
        'if { src_http_req_rate(base_rate_limiter) gt 5 }' in text
    )
    assert (
        'http-request deny deny_status 429 '
        'if { src_http_req_rate(burst_rate_limiter) gt 3 }' in text
    )


def test_key_from_config():
    text = '    http-request  set-header X-oVirt-Metadata-Key abc-_123\n'
    assert keys.key_from_config(text) == 'abc-_123'
    assert keys.key_from_config('nothing here\n') is None


def test_new_key_is_unique_and_long():
    a, b = keys.new_key(), keys.new_key()
    assert a != b
    assert len(a) >= 43


def test_keystore_check():
    store = keys.KeyStore()
    store.set(NETWORK_ID, KEY)
    assert store.check(NETWORK_ID, KEY)
    assert not store.check(NETWORK_ID, KEY + 'x')
    assert not store.check(NETWORK_ID2, KEY)
    assert not store.check(NETWORK_ID, None)
    store.remove(NETWORK_ID)
    assert not store.check(NETWORK_ID, KEY)


def _write_pid(manager, network_id, pid):
    with open(manager.pid_path(network_id), 'w') as f:
        f.write('%d\n' % pid)


def _fake_proc(cmdlines):
    """Patch haproxy._read for /proc/<pid>/cmdline paths."""
    real_read = haproxy._read  # pylint: disable=protected-access

    def read(path):
        if path.startswith('/proc/'):
            pid = int(path.split('/')[2])
            return cmdlines.get(pid)
        return real_read(path)

    return mock.patch.object(haproxy, '_read', read)


def test_is_running_our_process(manager):
    _write_pid(manager, NETWORK_ID, 1234)
    cmdline = '\0'.join(
        ['/usr/sbin/haproxy', '-f', manager.conf_path(NETWORK_ID), '']
    )
    with _fake_proc({1234: cmdline}):
        assert manager.is_running(NETWORK_ID)
        assert manager.pid(NETWORK_ID) == 1234


def test_is_running_config_through_symlink(manager, cfg, tmpdir):
    # haproxy started with /var/run/... (a symlink to /run) by an older
    # agent whose state-dir was /var/run/ovirt-ovn-metadata-agent.
    link = tmpdir.join('var-run')
    link.mksymlinkto(os.path.dirname(cfg.default.state_dir))
    conf = os.path.join(
        str(link),
        os.path.basename(cfg.default.state_dir),
        os.path.basename(manager.conf_path(NETWORK_ID)),
    )
    _write_pid(manager, NETWORK_ID, 1234)
    with _fake_proc({1234: '\0'.join(['/usr/sbin/haproxy', '-f', conf, ''])}):
        assert manager.pid(NETWORK_ID) == 1234


def test_is_running_relative_config_is_not_ours(manager):
    _write_pid(manager, NETWORK_ID, 1234)
    relative = os.path.relpath(manager.conf_path(NETWORK_ID))
    with _fake_proc(
        {1234: '\0'.join(['/usr/sbin/haproxy', '-f', relative, ''])}
    ):
        assert not manager.is_running(NETWORK_ID)


def test_is_running_foreign_pid(manager):
    _write_pid(manager, NETWORK_ID, 1234)
    other_conf = manager.conf_path(NETWORK_ID2)
    with _fake_proc(
        {1234: '\0'.join(['/usr/sbin/haproxy', '-f', other_conf, ''])}
    ):
        assert not manager.is_running(NETWORK_ID)
    with _fake_proc({1234: 'sshd\0-D\0'}):
        assert not manager.is_running(NETWORK_ID)
    with _fake_proc({}):
        assert not manager.is_running(NETWORK_ID)


def test_is_running_without_pid_file(manager):
    assert not manager.is_running(NETWORK_ID)


def test_running_networks(manager, cfg):
    _write_pid(manager, NETWORK_ID, 1)
    _write_pid(manager, NETWORK_ID2, 2)
    for name in ('junk.pid', 'metadata.sock', NETWORK_ID + '.conf'):
        open(os.path.join(cfg.default.state_dir, name), 'w').close()
    assert manager.running_networks() == sorted([NETWORK_ID, NETWORK_ID2])


def test_start(manager, nl):
    nl.add_netns('ovnmeta-' + NETWORK_ID)
    with mock.patch('ovirt_ovn_metadata_agent.utils.run') as run:
        manager.start(metadata_port(NETWORK_ID))
    conf = manager.conf_path(NETWORK_ID)
    assert run.call_args_list == [
        mock.call(['/usr/sbin/haproxy', '-c', '-q', '-f', conf]),
    ]
    assert nl.spawned == [
        ('ovnmeta-' + NETWORK_ID, ['/usr/sbin/haproxy', '-f', conf])
    ]
    assert os.stat(conf).st_mode & 0o777 == 0o640
    with open(conf) as f:
        key = keys.key_from_config(f.read())
    assert manager.keystore.check(NETWORK_ID, key)


def test_start_failure_forgets_key(manager, nl):
    nl.add_netns('ovnmeta-' + NETWORK_ID)
    nl.spawn_result = (1, 'bad')
    with mock.patch('ovirt_ovn_metadata_agent.utils.run'):
        with pytest.raises(haproxy.utils.CommandError):
            manager.start(metadata_port(NETWORK_ID))
    assert not manager.keystore.has(NETWORK_ID)


def test_start_check_failure(manager, nl):
    error = haproxy.utils.CommandError(['haproxy'], 1, 'bad')
    with mock.patch('ovirt_ovn_metadata_agent.utils.run', side_effect=error):
        with pytest.raises(haproxy.utils.CommandError):
            manager.start(metadata_port(NETWORK_ID))
    assert nl.spawned == []
    assert not manager.keystore.has(NETWORK_ID)


def test_adopt_loads_key(manager):
    _write_pid(manager, NETWORK_ID, 1234)
    with open(manager.conf_path(NETWORK_ID), 'w') as f:
        f.write(manager.render(NETWORK_ID, KEY))
    cmdline = '\0'.join(['haproxy', '-f', manager.conf_path(NETWORK_ID)])
    with _fake_proc({1234: cmdline}):
        assert manager.adopt(NETWORK_ID)
    assert manager.keystore.check(NETWORK_ID, KEY)


def test_adopt_dead_process(manager):
    _write_pid(manager, NETWORK_ID, 1234)
    with _fake_proc({}):
        assert not manager.adopt(NETWORK_ID)
    assert not manager.keystore.has(NETWORK_ID)


def test_stop_removes_files(manager):
    _write_pid(manager, NETWORK_ID, 1234)
    open(manager.conf_path(NETWORK_ID), 'w').close()
    manager.keystore.set(NETWORK_ID, KEY)
    cmdline = '\0'.join(['haproxy', '-f', manager.conf_path(NETWORK_ID)])
    with _fake_proc({1234: cmdline}), mock.patch.object(
        haproxy.HaproxyManager, '_kill'
    ) as kill:
        manager.stop(NETWORK_ID)
    kill.assert_called_once_with(1234, manager.cfg.haproxy.stop_timeout)
    assert not os.path.exists(manager.pid_path(NETWORK_ID))
    assert not os.path.exists(manager.conf_path(NETWORK_ID))
    assert not manager.keystore.has(NETWORK_ID)


def test_stop_does_not_kill_foreign_process(manager):
    _write_pid(manager, NETWORK_ID, 1234)
    with _fake_proc({1234: 'sshd\0'}), mock.patch.object(
        haproxy.HaproxyManager, '_kill'
    ) as kill:
        manager.stop(NETWORK_ID)
    kill.assert_not_called()
    assert not os.path.exists(manager.pid_path(NETWORK_ID))
