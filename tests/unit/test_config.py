import logging

import pytest

from ovirt_ovn_metadata_agent import config


def write(tmpdir, name, text):
    path = tmpdir.join(name)
    path.write(text)
    return str(path)


def test_defaults():
    cfg = config.load([])
    assert cfg.default.state_dir == '/run/ovirt-ovn-metadata-agent'
    assert cfg.default.provision_mode == 'local-vms'
    assert cfg.default.resync_interval == 60
    assert cfg.default.teardown_grace == 60
    assert cfg.default.log_level == 'INFO'
    assert cfg.ovn.ovn_sb_remote is None
    assert cfg.ovn.ovn_sb_private_key == '/etc/pki/vdsm/ovn/ovn-key.pem'
    assert cfg.ovn.integration_bridge is None
    assert cfg.haproxy.binary == '/usr/sbin/haproxy'
    assert cfg.haproxy.user == 'ovirt-ovn-metadata'
    assert cfg.haproxy.rate_limit is False
    assert cfg.haproxy.burst_query_rate_limit == 10


def test_conf_d_overrides_in_order(tmpdir):
    main = write(
        tmpdir,
        'agent.conf',
        '[DEFAULT]\nteardown-grace=5\n[OVN]\novn-sb-remote=tcp:a:6642\n',
    )
    tmpdir.mkdir('conf.d')
    write(tmpdir, 'conf.d/20-b.conf', '[DEFAULT]\nteardown-grace=20\n')
    write(tmpdir, 'conf.d/10-a.conf', '[DEFAULT]\nteardown-grace=10\n')
    write(tmpdir, 'conf.d/ignored.txt', '[DEFAULT]\nteardown-grace=99\n')
    paths = config.default_paths(main)
    assert [p.split('/')[-1] for p in paths] == [
        'agent.conf',
        '10-a.conf',
        '20-b.conf',
    ]
    cfg = config.load(paths)
    assert cfg.default.teardown_grace == 20
    assert cfg.ovn.ovn_sb_remote == 'tcp:a:6642'


def test_default_section_does_not_leak(tmpdir):
    path = write(
        tmpdir, 'a.conf', '[DEFAULT]\nresync-interval=5\n[HAPROXY]\nuser=x\n'
    )
    cfg = config.load([path])
    assert cfg.haproxy.user == 'x'
    assert not hasattr(cfg.haproxy, 'resync_interval')


def test_types(tmpdir):
    path = write(
        tmpdir,
        'a.conf',
        '[DEFAULT]\nprovision-mode=all\nlog-level=debug\n'
        '[HAPROXY]\nrate-limit=yes\nbase-window-duration=30\n',
    )
    cfg = config.load([path])
    assert cfg.default.provision_mode == 'all'
    assert cfg.default.log_level == 'DEBUG'
    assert cfg.haproxy.rate_limit is True
    assert cfg.haproxy.base_window_duration == 30


@pytest.mark.parametrize(
    'text',
    [
        '[DEFAULT]\nresync-interval=soon\n',
        '[DEFAULT]\nprovision-mode=some\n',
        '[HAPROXY]\nrate-limit=maybe\n',
    ],
)
def test_bad_values(tmpdir, text):
    with pytest.raises(config.ConfigError):
        config.load([write(tmpdir, 'a.conf', text)])


def test_unknown_options_warn(tmpdir, caplog):
    caplog.set_level(logging.WARNING)
    path = write(
        tmpdir,
        'a.conf',
        '[DEFAULT]\nfoo=1\n[NOPE]\nbar=2\n[ENGINE]\nurl=x\n',
    )
    config.load([path])
    text = caplog.text
    assert 'foo' in text
    assert 'NOPE' in text


def test_sample_config_matches_defaults():
    cfg = config.load(['etc/ovirt-ovn-metadata-agent.conf'])
    defaults = config.load([])
    for section in (
        'default',
        'ovn',
        'haproxy',
        'engine',
        'metadata',
        'vendordata',
        'hook',
    ):
        assert vars(getattr(cfg, section)) == vars(getattr(defaults, section))


def test_phase4_defaults():
    cfg = config.load([])
    assert cfg.metadata.imdsv2 == 'off'
    assert cfg.metadata.meta_sources == ()
    assert cfg.metadata.ec2_instance_tags is False
    assert cfg.metadata.user_data_template is None
    assert cfg.vendordata.static_dir == (
        '/etc/ovirt-ovn-metadata-agent/vendor-data.d'
    )
    assert cfg.vendordata.dynamic_targets == ()
    assert cfg.vendordata.dynamic_timeout == 5
    assert cfg.vendordata.dynamic_ca_file is None


def test_phase4_values(tmpdir):
    path = write(
        tmpdir,
        'a.conf',
        '[METADATA]\nimdsv2=required\n'
        'meta-sources=tags, custom-properties comment,description\n'
        'user-data-template=/etc/x.j2\n'
        '[VENDORDATA]\n'
        'dynamic-targets=a@http://h:8/v, b@https://u:p@h/x\n',
    )
    cfg = config.load([path])
    assert cfg.metadata.imdsv2 == 'required'
    assert cfg.metadata.meta_sources == (
        'tags',
        'custom-properties',
        'comment',
        'description',
    )
    assert cfg.metadata.user_data_template == '/etc/x.j2'
    assert cfg.vendordata.dynamic_targets == (
        ('a', 'http://h:8/v'),
        ('b', 'https://u:p@h/x'),
    )


@pytest.mark.parametrize(
    'text, message',
    [
        ('[METADATA]\nimdsv2=yes\n', 'yes'),
        ('[METADATA]\nmeta-sources=tags,labels\n', 'labels'),
        ('[VENDORDATA]\ndynamic-targets=http://h/\n', 'name'),
        ('[VENDORDATA]\ndynamic-targets=a@ftp://h/\n', 'name'),
        ('[VENDORDATA]\ndynamic-targets=static@http://h/\n', 'reserved'),
        ('[VENDORDATA]\ndynamic-targets=a@http://h/ a@http://g/\n', 'twice'),
    ],
)
def test_phase4_bad_values(tmpdir, text, message):
    with pytest.raises(config.ConfigError) as e:
        config.load([write(tmpdir, 'a.conf', text)])
    assert message in str(e.value)


def service_target(tmpdir, value):
    path = write(tmpdir, 'a.conf', '[SERVICE_PROXY]\ntarget=%s\n' % value)
    return config.load([path]).service_proxy.target


def test_service_proxy_is_off_by_default(tmpdir):
    assert config.load([]).service_proxy.target is None
    assert service_target(tmpdir, '') is None


@pytest.mark.parametrize(
    'value, target',
    [
        ('192.0.2.10:9443', ('192.0.2.10', 9443)),
        (' 192.0.2.10:1 ', ('192.0.2.10', 1)),
        ('[2001:DB8::1]:9443', ('2001:db8::1', 9443)),
    ],
)
def test_service_proxy_target(tmpdir, value, target):
    assert service_target(tmpdir, value) == target


@pytest.mark.parametrize(
    'value',
    [
        'ovks.example.com:9443',
        '192.0.2.10',
        '192.0.2.10:',
        '192.0.2.10:0',
        '192.0.2.10:65536',
        '192.0.2.10:9443 ssl',
        '[192.0.2.10]:9443',
        '2001:db8::1:9443',
        '[2001:db8::1]',
        '0.0.0.0:9443',
        '224.0.0.1:9443',
        ':9443',
    ],
)
def test_service_proxy_bad_target(tmpdir, value):
    with pytest.raises(config.ConfigError):
        service_target(tmpdir, value)


def test_service_proxy_sni_targets(tmpdir):
    cfg = config.load([])
    assert cfg.service_proxy.sni_targets == ()
    assert not cfg.service_proxy_enabled
    value = 'b.example@[2001:db8::1]:1, A.Example@192.0.2.10:9445'
    path = write(tmpdir, 'a.conf', '[SERVICE_PROXY]\nsni-targets=%s\n' % value)
    cfg = config.load([path])
    assert cfg.service_proxy.sni_targets == (
        ('a.example', ('192.0.2.10', 9445)),
        ('b.example', ('2001:db8::1', 1)),
    )
    assert cfg.service_proxy.target is None
    assert cfg.service_proxy_enabled


@pytest.mark.parametrize(
    'line',
    [
        'sni-targets=192.0.2.10:9445',
        'sni-targets=@192.0.2.10:9445',
        'sni-targets=a.example@',
        'sni-targets=a.example@b.example:9445',
        'sni-targets=a.example@192.0.2.10',
        'sni-targets=-i@192.0.2.10:9445',
        'sni-targets=*.example@192.0.2.10:9445',
        'sni-targets=a..example@192.0.2.10:9445',
        'sni-targets=a}@192.0.2.10:9445',
        'sni-targets=a.example@192.0.2.10:1,A.example@192.0.2.10:2',
        'max-connections-per-source=0',
        'keepalive-count=128',
        'max-connections=',
    ],
)
def test_service_proxy_bad_option(tmpdir, line):
    path = write(tmpdir, 'a.conf', '[SERVICE_PROXY]\n%s\n' % line)
    with pytest.raises(config.ConfigError):
        config.load([path])
