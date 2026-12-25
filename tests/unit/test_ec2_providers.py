"""Phase 4.2: EC2 meta-data providers in drop-in directories."""

import json
import logging
import threading
import time

import pytest

from ovirt_ovn_metadata_agent import config
from ovirt_ovn_metadata_agent import constants
from ovirt_ovn_metadata_agent.metadata import ec2_providers
from ovirt_ovn_metadata_agent.vendordata import dynamic

from .metadata_env import VM_ID
from .metadata_env import Clock
from .metadata_env import Env
from .test_api import CLIENT
from .test_api import body_json
from .test_api import make_api
from .test_dropins import UnixHandler
from .test_dropins import UnixServer

ASG = 'unix:/run/asg/ec2.sock'
ANSWER = {
    'autoscaling': {'target-lifecycle-state': 'InService'},
    'spot': {
        'instance-action': '{"action": "terminate"}',
        'termination-time': '2026-12-25T10:00:00Z',
    },
    'events': {'recommendations': {'rebalance': '{"noticeTime": "x"}'}},
    'tags': {'aws:autoscaling:groupName': 'web'},
}
LATEST = '/latest/meta-data/'


def write(directory, name, text, mode=0o644):
    directory.ensure(dir=True)
    path = directory.join(name)
    path.write(text)
    path.chmod(mode)
    return path


def provider_text(paths, url=ASG, **options):
    lines = ['[EC2]', 'url=' + url, 'paths=' + paths]
    lines += ['%s=%s' % (k.replace('_', '-'), v) for k, v in options.items()]
    return '\n'.join(lines) + '\n'


class FakePost(object):
    """answers: {url: dict | bytes | Exception}; may change between
    calls."""

    def __init__(self, answers=None, delay=0):
        self.answers = answers if answers is not None else {}
        self.calls = []
        self.delay = delay

    def __call__(self, url, body, timeout, context):
        self.calls.append((url, json.loads(body.decode()), timeout))
        if self.delay:
            time.sleep(self.delay)
        answer = self.answers[url]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, dict):
            return json.dumps(answer).encode()
        return answer


class Setup(object):
    def __init__(self, tmpdir, answers=None, post=None, **cfg):
        """post: the real transport instead of FakePost(answers)."""
        self.env = Env(tmpdir, **cfg)
        self.env.start()
        self.lib = tmpdir.join('lib', 'ec2-meta.d')
        self.etc = tmpdir.join('ec2-meta.d')
        self.api = make_api(self.env)
        self.clock = Clock(1000.0)
        self.post = FakePost(answers)
        self.api.ec2_providers = ec2_providers.Ec2Providers(
            (str(self.lib), str(self.etc)),
            ca_file='/etc/ca.pem',
            post=post or self.post,
            clock=self.clock,
        )

    def provider(self, name, paths, admin=False, **options):
        return write(
            self.etc if admin else self.lib,
            name,
            provider_text(paths, **options),
        )

    def get(self, path, headers=None):
        return self.api.handle(path, CLIENT, headers=headers)

    def text(self, path):
        response = self.get(path)
        return response.body if response.status == 200 else response.status

    def providers(self):
        return self.api.ec2_providers.providers()


@pytest.fixture
def s(tmpdir):
    return Setup(tmpdir, {ASG: dict(ANSWER)})


# 1. Files.


def test_order_override_mask(s):
    s.provider('20-asg.conf', 'autoscaling')
    s.provider('10-spot.conf', 'spot', url='http://spot/')
    s.provider('30-gone.conf', 'events', url='http://gone/')
    s.provider('20-asg.conf', 'autoscaling', admin=True, timeout=1)
    write(s.etc, '30-gone.conf', '')
    providers = s.providers()
    assert [(p.name, p.url, p.timeout) for p in providers] == [
        ('10-spot', 'http://spot/', 2),
        ('20-asg', ASG, 1),
    ]
    assert providers[0].paths == (('spot',),)
    assert providers[0].ca_file == '/etc/ca.pem'
    assert (providers[0].cache_ttl, providers[0].negative_ttl) == (5, 60)
    assert (providers[0].stale_ttl, providers[0].tags) == (600, False)


@pytest.mark.parametrize(
    'text, message',
    [
        (provider_text('placement'), 'built-in'),
        (provider_text('instance-id/x'), 'built-in'),
        (provider_text('tags'), 'built-in'),
        (provider_text('public-ipv4'), 'built-in'),
        (provider_text('a/../b'), 'invalid path'),
        (provider_text('a//b'), 'invalid path'),
        (provider_text('a b/c,a'), 'overlap'),
        (provider_text('a:b'), 'invalid path'),
        (provider_text(''), 'no paths'),
        ('paths=a\n', 'section'),
        ('[OTHER]\npaths=a\n', 'no [EC2] section'),
        (provider_text('a', url='ftp://x/'), 'unix:/<socket>'),
        (provider_text('a', timeout=0), 'positive'),
        (provider_text('a', stale_ttl=-1), 'negative'),
        (provider_text('a', cache_ttl='x'), 'could not convert'),
        (provider_text('a', tags='maybe'), 'Not a boolean'),
        (provider_text('a', ca_file='ca.pem'), 'absolute'),
        (provider_text('a', cache='5'), 'unknown options: cache'),
    ],
)
def test_bad_files(s, caplog, text, message):
    bad = write(s.lib, 'bad.conf', text)
    s.provider('ok.conf', 'z')
    with caplog.at_level(logging.ERROR):
        assert [p.name for p in s.providers()] == ['ok']
        s.providers()
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert str(bad) in caplog.text and message in caplog.text


def test_overlap_with_earlier_provider(s, caplog):
    first = s.provider('10-a.conf', 'spot')
    late = s.provider('20-b.conf', 'events, spot/termination-time')
    s.provider('30-c.conf', 'events/maintenance')
    with caplog.at_level(logging.ERROR):
        assert [p.name for p in s.providers()] == ['10-a', '30-c']
        s.providers()
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert str(late) in caplog.text and str(first) in caplog.text


# 3. Answers.


def test_branches(s):
    s.provider('asg.conf', 'autoscaling, spot, events/recommendations')
    listing = s.text(LATEST).split('\n')
    assert 'autoscaling/' in listing and 'spot/' in listing
    assert 'events/' in listing and 'instance-id' in listing
    assert s.text(LATEST + 'autoscaling/target-lifecycle-state') == (
        'InService'
    )
    assert s.text(LATEST + 'spot') == 'instance-action\ntermination-time'
    assert json.loads(s.text(LATEST + 'spot/instance-action')) == {
        'action': 'terminate'
    }
    assert s.text(LATEST + 'events/') == 'recommendations/'
    assert s.text(LATEST + 'events/recommendations/rebalance') == (
        '{"noticeTime": "x"}'
    )
    assert s.text(LATEST + 'spot/nothing') == 404
    assert s.text(LATEST + 'instance-id') == VM_ID


def test_sibling_paths_of_two_providers(s):
    s.post.answers['unix:/b'] = {'events': {'maintenance': {'x': '1'}}}
    s.provider('a.conf', 'events/recommendations')
    s.provider('b.conf', 'events/maintenance', url='unix:/b')
    assert s.text(LATEST + 'events/') == 'maintenance/\nrecommendations/'
    assert s.text(LATEST + 'events/maintenance/x') == '1'


# 4. What is left out.


def test_left_out(s, caplog):
    s.post.answers[ASG] = {
        'autoscaling': {
            'ok': 'yes',
            'number': 5,
            'flag': True,
            'list': ['a'],
            'none': None,
            '..': 'x',
            'a': {'b': {'c': {'d': {'e': {'f': {'g': 'deep-8'}}}}}},
            'z': {'b': {'c': {'d': {'e': {'f': {'g': {'h': 'deep-9'}}}}}}},
        },
        'events': 'leaf where a directory belongs',
        'other': {'x': '1'},
        'tags': {'k': 'v'},
    }
    s.provider('asg.conf', 'autoscaling, events/recommendations')
    with caplog.at_level(logging.ERROR):
        listing = s.text(LATEST).split('\n')
        s.clock.now += 10
        s.text(LATEST)
    assert 'autoscaling/' in listing
    assert 'events/' not in listing and 'other/' not in listing
    assert s.text(LATEST + 'autoscaling') == 'a/\nok'
    assert s.text(LATEST + 'autoscaling/a/b/c/d/e/f/g') == 'deep-8'
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    message = caplog.text
    for name in (
        'autoscaling/number',
        'autoscaling/flag',
        'autoscaling/list',
        'autoscaling/none',
        'autoscaling/..',
        'autoscaling/z/b/c/d/e/f/g/h',
        'events',
        'other',
        'tags',
    ):
        assert name in message, name
    assert 'deep-9' not in message and 'leaf where' not in message


@pytest.mark.parametrize(
    'answer', [b'not json', b'[1]', dynamic.TargetError('answer larger')]
)
def test_bad_answers(s, answer):
    s.post.answers[ASG] = answer
    s.provider('asg.conf', 'autoscaling')
    assert 'autoscaling/' not in s.text(LATEST)
    assert s.text(LATEST + 'instance-id') == VM_ID


# 4a. Request body.


def test_request_body(s):
    s.provider('asg.conf', 'autoscaling', timeout=1.5)
    s.text(LATEST + 'autoscaling/')
    url, body, timeout = s.post.calls[0]
    assert (url, timeout) == (ASG, 1.5)
    assert body['vm-id'] == body['instance-id'] == VM_ID
    assert body['project-id'] == 'dc-id'


def test_request_body_per_boot(tmpdir):
    s = Setup(
        tmpdir, {ASG: dict(ANSWER)}, metadata_instance_id_mode='per-boot'
    )
    s.provider('asg.conf', 'autoscaling')
    s.text(LATEST + 'autoscaling/')
    body = s.post.calls[0][1]
    assert body['vm-id'] == VM_ID
    assert body['instance-id'] != VM_ID


def test_vendor_target_body_per_boot(tmpdir):
    env = Env(tmpdir, metadata_instance_id_mode='per-boot')
    env.start()
    metadata_api = make_api(env)
    post = FakePost({'unix:/t': {'a': '1'}})
    metadata_api.dynamic_vendor = dynamic.DynamicVendorData(
        (('t', 'unix:/t'),), post=post
    )
    body_json(
        metadata_api.handle('/openstack/latest/vendor_data2.json', CLIENT)
    )
    body = post.calls[0][1]
    assert body['vm-id'] == VM_ID and body['instance-id'] != VM_ID


# 4b. One request at a time.


def test_single_flight(tmpdir):
    s = Setup(tmpdir, {ASG: dict(ANSWER)})
    s.post.delay = 0.2
    s.provider('asg.conf', 'autoscaling')
    results = []

    def worker():
        results.append(s.text(LATEST + 'autoscaling/target-lifecycle-state'))

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == ['InService'] * 5
    assert len(s.post.calls) == 1


# 5-7. 404, errors, cache.


def test_not_served_404(s):
    s.post.answers[ASG] = dynamic.TargetError('HTTP 404', 404)
    s.provider('asg.conf', 'autoscaling', negative_cache_ttl=60)
    assert s.text(LATEST + 'autoscaling/') == 404
    s.clock.now += 59
    assert s.text(LATEST + 'autoscaling/') == 404
    assert len(s.post.calls) == 1
    s.post.answers[ASG] = dict(ANSWER)
    s.clock.now += 2
    assert s.text(LATEST + 'autoscaling/target-lifecycle-state') == (
        'InService'
    )
    assert len(s.post.calls) == 2


@pytest.mark.parametrize(
    'failure',
    [
        dynamic.TargetError('timed out'),
        dynamic.TargetError('HTTP 500', 500),
        b'not json',
    ],
)
def test_stale_answer(s, caplog, failure):
    s.provider('asg.conf', 'autoscaling', cache_ttl=5, stale_ttl=100)
    path = LATEST + 'autoscaling/target-lifecycle-state'
    assert s.text(path) == 'InService'
    s.post.answers[ASG] = failure
    s.clock.now += 6
    with caplog.at_level(logging.WARNING):
        assert s.text(path) == 'InService'
    assert 'serving its last answer' in caplog.text
    # Failures are cached for cache-ttl too.
    s.clock.now += 1
    assert s.text(path) == 'InService'
    assert len(s.post.calls) == 2
    s.clock.now += 100
    assert s.text(path) == 404
    assert s.text(LATEST + 'hostname') == 'full-vm'


def test_404_forgets_last_answer(s):
    s.provider('asg.conf', 'autoscaling', cache_ttl=5, negative_cache_ttl=5)
    path = LATEST + 'autoscaling/target-lifecycle-state'
    assert s.text(path) == 'InService'
    s.post.answers[ASG] = dynamic.TargetError('HTTP 404', 404)
    s.clock.now += 6
    assert s.text(path) == 404
    s.post.answers[ASG] = dynamic.TargetError('timed out')
    s.clock.now += 6
    assert s.text(path) == 404


def test_cache_ttl(s):
    s.provider('asg.conf', 'autoscaling', cache_ttl=5)
    path = LATEST + 'autoscaling/target-lifecycle-state'
    assert s.text(path) == 'InService'
    s.post.answers[ASG] = {'autoscaling': {'target-lifecycle-state': 'T'}}
    s.clock.now += 4
    assert s.text(path) == 'InService'
    s.text(LATEST)
    assert len(s.post.calls) == 1
    s.clock.now += 2
    assert s.text(path) == 'T'
    assert len(s.post.calls) == 2


def test_changed_file_drops_cache(s):
    path = s.provider('asg.conf', 'autoscaling', cache_ttl=60)
    s.text(LATEST + 'autoscaling/')
    path.write(provider_text('autoscaling', cache_ttl=30))
    path.setmtime(path.mtime() + 10)
    s.text(LATEST + 'autoscaling/')
    assert len(s.post.calls) == 2


# 8. Tags.


PROVIDER_TAGS = {
    'aws:autoscaling:groupName': 'web',
    'role': 'provider',
    'new': 'n',
}


def tags_setup(tmpdir, instance_tags=True):
    s = Setup(
        tmpdir,
        {ASG: dict(ANSWER, tags=PROVIDER_TAGS)},
        metadata_meta_sources=('custom-properties',),
        metadata_ec2_instance_tags=instance_tags,
    )
    s.env.rest.vm = s.env.rest.vm._replace(
        custom_properties=(
            ('role', 'vm'),
            ('aws:autoscaling:groupName', 'vm-value'),
        )
    )
    return s


def test_tags(tmpdir):
    s = tags_setup(tmpdir)
    s.provider('asg.conf', 'autoscaling', tags='true')
    base = LATEST + 'tags/instance/'
    assert s.text(base + 'aws:autoscaling:groupName') == 'web'
    assert s.text(base + 'role') == 'vm'
    assert s.text(base + 'new') == 'n'
    assert s.text('/2009-04-04/meta-data/tags/instance/new') == 404


def test_tags_off(tmpdir):
    s = tags_setup(tmpdir, instance_tags=False)
    s.provider('asg.conf', 'autoscaling', tags='true')
    assert s.text(LATEST + 'tags/instance/new') == 404
    assert s.post.calls == []


def test_tags_not_asked(tmpdir):
    s = tags_setup(tmpdir)
    s.provider('asg.conf', 'autoscaling')
    assert s.text(LATEST + 'tags/instance/role') == 'vm'
    assert s.text(LATEST + 'tags/instance/new') == 404
    assert s.post.calls == []


def test_tags_first_provider_wins(tmpdir):
    s = tags_setup(tmpdir)
    s.post.answers['unix:/b'] = {'tags': {'aws:autoscaling:groupName': 'b'}}
    s.provider('a.conf', 'autoscaling', tags='true')
    s.provider('b.conf', 'b', url='unix:/b', tags='true')
    assert s.text(LATEST + 'tags/instance/aws:autoscaling:groupName') == (
        'web'
    )


# 9-12. When providers are asked.


def test_only_latest(s):
    s.provider('asg.conf', 'autoscaling')
    assert 'autoscaling/' not in s.text('/2009-04-04/meta-data/')
    assert s.text('/2009-04-04/meta-data/autoscaling/') == 404
    assert s.post.calls == []


def test_imdsv2_required(tmpdir):
    s = Setup(tmpdir, {ASG: dict(ANSWER)}, metadata_imdsv2='required')
    s.provider('asg.conf', 'autoscaling')
    assert s.get(LATEST + 'autoscaling/').status == 401
    assert s.post.calls == []
    token = s.api.handle(
        '/latest/api/token',
        CLIENT,
        method='PUT',
        headers={'x-aws-ec2-metadata-token-ttl-seconds': '60'},
    ).body
    response = s.get(
        LATEST + 'autoscaling/target-lifecycle-state',
        headers={'x-aws-ec2-metadata-token': token},
    )
    assert (response.status, response.body) == (200, 'InService')


@pytest.mark.parametrize(
    'path',
    [
        'hostname',
        'placement/availability-zone',
        'public-keys/',
        'spot/',
        'events/',
    ],
)
def test_other_paths_do_not_ask(s, path):
    s.provider('asg.conf', 'autoscaling')
    s.text(LATEST + path)
    s.text('/openstack/latest/meta_data.json')
    assert s.post.calls == []


def test_parent_of_nested_path_asks(s):
    s.provider('asg.conf', 'events/recommendations')
    assert s.text(LATEST + 'events') == 'recommendations/'
    assert len(s.post.calls) == 1


def test_added_without_restart(s):
    assert 'autoscaling/' not in s.text(LATEST)
    s.provider('asg.conf', 'autoscaling')
    assert 'autoscaling/' in s.text(LATEST)


# 13. Nothing configured.


def test_empty_directories(tmpdir):
    plain = Env(tmpdir.mkdir('plain'))
    plain.start()
    s = Setup(tmpdir.mkdir('s'))
    s.lib.ensure(dir=True)
    s.etc.ensure(dir=True)
    for path in (LATEST, LATEST + 'instance-id', '/2009-04-04/meta-data/'):
        assert s.get(path) == make_api(plain).handle(path, CLIENT), path


def test_host_directories_by_default():
    cfg = config.load([])
    assert cfg.metadata.ec2_providers_dir == (
        constants.CONF_DIR + '/ec2-meta.d'
    )
    assert cfg.metadata.package_ec2_providers_dir == (
        '/usr/lib/ovirt-ovn-metadata-agent/ec2-meta.d'
    )


# Through a unix socket: a large answer is refused.


def test_large_answer_over_unix_socket(tmpdir):
    path = str(tmpdir.join('p.sock'))
    if len(path) > 100:
        pytest.skip('tmpdir path too long for a unix socket')
    srv = UnixServer(path, UnixHandler)
    srv.requests = []
    big = {'autoscaling': {'x': 'y' * (constants.VENDOR_DATA_MAX_BYTES + 1)}}
    srv.answer = (200, json.dumps(big).encode())
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        s = Setup(tmpdir, post=dynamic.http_post)
        s.provider('asg.conf', 'autoscaling', url='unix:' + path)
        assert 'autoscaling/' not in s.text(LATEST)
        srv.answer = (200, json.dumps(ANSWER).encode())
        s.clock.now += 10
        assert s.text(LATEST + 'autoscaling/target-lifecycle-state') == (
            'InService'
        )
        assert srv.requests[0][1]['vm-id'] == VM_ID
    finally:
        srv.shutdown()
        srv.server_close()
