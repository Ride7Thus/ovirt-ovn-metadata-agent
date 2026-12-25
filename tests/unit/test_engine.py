import logging
import threading
import time
from unittest import mock

import ovirtsdk4 as sdk
import pytest
from ovirtsdk4 import types

from ovirt_ovn_metadata_agent.engine import cache
from ovirt_ovn_metadata_agent.engine import client as client_mod
from ovirt_ovn_metadata_agent.engine import locator as locator_mod

from . import engine_fixtures as fx
from .metadata_env import Clock

PASSWORD = 'Pw-0f-the-service'
TOKEN = 'tok-123456'


class FakeConnection(object):
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.system = mock.Mock(name='system')
        self.closed = False

    def system_service(self):
        return self.system

    def authenticate(self):
        return TOKEN

    def close(self, logout=True):
        self.closed = True


@pytest.fixture
def password_file(tmpdir):
    path = tmpdir.join('engine.secret')
    path.write(PASSWORD + '\n')
    return str(path)


def make_client(password_file, retries=2):
    made = []

    def connect(**kwargs):
        conn = FakeConnection(**kwargs)
        made.append(conn)
        return conn

    sleeps = []
    client = client_mod.EngineClient(
        'https://engine.example.com/ovirt-engine/',
        '/ca.pem',
        'ovirt-ovn-metadata@internal',
        password_file,
        timeout=7,
        retries=retries,
        connect=connect,
        sleep=sleeps.append,
    )
    return client, made, sleeps


def test_connection(password_file):
    client, made, _ = make_client(password_file)
    assert client.call('x', lambda system: system) is made[0].system
    client.call('y', lambda system: None)
    assert len(made) == 1
    assert made[0].kwargs == {
        'url': 'https://engine.example.com/ovirt-engine/api',
        'username': 'ovirt-ovn-metadata@internal',
        'password': PASSWORD,
        'ca_file': '/ca.pem',
        'timeout': 7,
    }


def test_retry_pauses():
    assert client_mod.retry_pauses(3) == (0.5, 1, 2)
    assert client_mod.retry_pauses(0) == ()


@pytest.mark.parametrize(
    'error, reconnect',
    [
        (sdk.ConnectionError('refused'), True),
        (sdk.TimeoutError('slow'), False),
        (sdk.Error('bad gateway', code=502), False),
    ],
)
def test_transient_errors_retried(password_file, error, reconnect):
    client, made, sleeps = make_client(password_file)
    calls = []

    def fn(system):
        calls.append(system)
        if len(calls) < 3:
            raise error
        return 'ok'

    assert client.call('VM x', fn) == 'ok'
    assert sleeps == [0.5, 1]
    assert len(made) == (3 if reconnect else 1)


def test_retries_exhausted(password_file):
    client, _, sleeps = make_client(password_file)

    def fn(system):
        raise sdk.Error('unavailable', code=503)

    with pytest.raises(client_mod.EngineError) as info:
        client.call('VM x', fn)
    assert info.value.status == 503
    assert sleeps == [0.5, 1]
    with pytest.raises(client_mod.EngineError):
        client.call('VM x', fn, retry=False)
    assert sleeps == [0.5, 1]


def test_client_errors_not_retried(password_file):
    client, _, sleeps = make_client(password_file)

    def fn(system):
        raise sdk.Error('bad request', code=400)

    with pytest.raises(client_mod.EngineError) as info:
        client.call('VM x', fn)
    assert info.value.status == 400
    assert sleeps == []


def test_not_found(password_file):
    client, _, _ = make_client(password_file)

    def fn(system):
        raise sdk.NotFoundError('gone', code=404)

    with pytest.raises(client_mod.NotFound):
        client.call('VM x', fn)


def test_auth_error_resets_connection(password_file):
    client, made, sleeps = make_client(password_file)

    def fn(system):
        raise sdk.AuthError('Error during SSO authentication ' + PASSWORD)

    with pytest.raises(client_mod.EngineError) as info:
        client.call('VM x', fn)
    assert PASSWORD not in str(info.value)
    assert 'ovirt-ovn-metadata@internal' in str(info.value)
    assert made[0].closed
    assert sleeps == []
    client.call('again', lambda system: None)
    assert len(made) == 2


def test_password_file_missing(tmpdir):
    client, made, _ = make_client(str(tmpdir.join('missing')))
    with pytest.raises(client_mod.EngineError):
        client.call('VM x', lambda system: None)
    assert made == []


def test_no_secrets_in_errors_and_log(password_file, caplog):
    caplog.set_level(logging.DEBUG)
    client, _, _ = make_client(password_file, retries=1)

    def fn(system):
        raise sdk.Error('failed with token %s and %s' % (TOKEN, PASSWORD))

    with pytest.raises(client_mod.EngineError) as info:
        client.call('VM x', fn)
    with pytest.raises(client_mod.EngineError) as quick:
        client.call_quick('VM x', fn, 1.5)
    for text in (str(info.value), str(quick.value), caplog.text):
        assert PASSWORD not in text
        assert TOKEN not in text


def test_call_quick(password_file):
    client, made, _ = make_client(password_file)
    assert client.call_quick('x', lambda system: system, 1.9) is (
        made[1].system
    )
    assert made[1].kwargs == {
        'url': 'https://engine.example.com/ovirt-engine/api',
        'token': TOKEN,
        'ca_file': '/ca.pem',
        'timeout': 1,
    }
    client.call_quick('x', lambda system: None, 1.9)
    assert len(made) == 2


def test_call_quick_budget_too_small(password_file):
    client, made, _ = make_client(password_file)
    with pytest.raises(client_mod.EngineError):
        client.call_quick('x', lambda system: None, 0.9)
    assert made == []


def test_call_quick_error_drops_connection(password_file):
    client, made, _ = make_client(password_file)

    def fn(system):
        raise sdk.TimeoutError('slow')

    with pytest.raises(client_mod.EngineError):
        client.call_quick('x', fn, 1)
    client.call_quick('x', lambda system: None, 1)
    assert len(made) == 3


def test_vm_queries(password_file):
    client, made, _ = make_client(password_file)
    vm = fx.sdk_vm('basic')
    system = None

    def system_of():
        return made[0].system

    client.call('init', lambda s: None)
    system = system_of()
    vm_service = system.vms_service.return_value.vm_service.return_value
    vm_service.get.return_value = vm
    assert client.vm(vm.id) is vm
    system.vms_service.return_value.vm_service.assert_called_with(vm.id)
    vm_service.get.assert_called_with(all_content=True)

    system.vms_service.return_value.list.return_value = [vm]
    assert client.search_vms('Vnic.mac=x') == [vm]
    system.vms_service.return_value.list.assert_called_with(
        search='Vnic.mac=x'
    )


def test_vm_run_once(password_file):
    client, made, _ = make_client(password_file)
    client.call('init', lambda s: None)
    client.call_quick('init', lambda s: None, 1)
    quick = made[1].system
    getter = quick.vms_service.return_value.vm_service.return_value.get
    getter.return_value = fx.sdk_vm('runonce')
    assert client.vm_run_once('id', 1.5) is True
    getter.return_value = fx.sdk_vm('basic')
    assert client.vm_run_once('id', 1.5) is False


# Caches.


def test_ttl_cache_expiry():
    clock = Clock(0)
    ttl = cache.TTLCache(30, clock=clock)
    loads = []

    def loader():
        loads.append(1)
        return len(loads)

    assert ttl.get_or_load('k', loader) == 1
    clock.now = 29
    assert ttl.get_or_load('k', loader) == 1
    clock.now = 30
    assert ttl.get_or_load('k', loader) == 2
    ttl.invalidate('k')
    assert ttl.get_or_load('k', loader) == 3


def test_ttl_cache_errors_not_cached():
    ttl = cache.TTLCache(30)

    def failing():
        raise client_mod.EngineError('down')

    with pytest.raises(client_mod.EngineError):
        ttl.get_or_load('k', failing)
    assert ttl.get_or_load('k', lambda: 'v') == 'v'


def test_ttl_cache_single_flight():
    ttl = cache.TTLCache(30)
    started = threading.Event()
    release = threading.Event()
    loads = []

    def loader():
        loads.append(1)
        started.set()
        release.wait(5)
        return 'v'

    results = []

    def worker():
        results.append(ttl.get_or_load('k', loader))

    threads = [threading.Thread(target=worker) for _ in range(10)]
    threads[0].start()
    started.wait(5)
    for thread in threads[1:]:
        thread.start()
    time.sleep(0.1)
    release.set()
    for thread in threads:
        thread.join(5)
    assert results == ['v'] * 10
    assert loads == [1]


def test_ttl_cache_other_keys_not_blocked():
    ttl = cache.TTLCache(30)
    release = threading.Event()
    started = threading.Event()

    def slow():
        started.set()
        release.wait(5)
        return 'slow'

    thread = threading.Thread(target=ttl.get_or_load, args=('a', slow))
    thread.start()
    started.wait(5)
    assert ttl.get_or_load('b', lambda: 'fast') == 'fast'
    release.set()
    thread.join(5)


def test_permanent_map():
    values = cache.PermanentMap()
    values.set('a', 1)
    values.set('b', 1)
    values.set('c', 2)
    values.discard_value(1)
    values.discard('missing')
    assert (values.get('a'), values.get('c'), len(values)) == (None, 2, 1)


# Locator.


def sdk_host(name, cluster_id):
    return types.Host(name=name, cluster=types.Cluster(id=cluster_id))


@pytest.fixture
def engine():
    fake = mock.Mock()
    fake.search_hosts.side_effect = lambda query: (
        [sdk_host('host1', 'cl-1')] if query == 'address=10.0.0.11' else []
    )
    fake.cluster.return_value = types.Cluster(
        name='C', data_center=types.DataCenter(id='dc-1')
    )
    fake.datacenter.return_value = types.DataCenter(name='My DC')
    fake.search_vms.return_value = [types.Vm(id='vm-1', name='vm')]
    return fake


@pytest.fixture
def netlink():
    fake = mock.Mock()
    fake.global_addresses.return_value = ['10.0.0.11', 'fd00::11']
    return fake


def make_locator(engine, netlink, datacenter=None):
    return locator_mod.Locator(
        engine,
        datacenter,
        'ovirtmgmt',
        nl=netlink,
        fqdn=lambda: 'host1.example.com',
    )


def test_datacenter_detected_once(engine, netlink):
    locator = make_locator(engine, netlink)
    assert locator.candidates() == [
        'host1.example.com',
        '10.0.0.11',
        'fd00::11',
    ]
    assert locator.datacenter() == 'My DC'
    assert locator.datacenter() == 'My DC'
    assert engine.search_hosts.call_args_list == [
        mock.call('address=host1.example.com'),
        mock.call('address=10.0.0.11'),
    ]
    engine.cluster.assert_called_once_with('cl-1')
    engine.datacenter.assert_called_once_with('dc-1')
    netlink.global_addresses.assert_called_with('ovirtmgmt')


def test_datacenter_configured(engine, netlink):
    assert make_locator(engine, netlink, 'Fixed').datacenter() == 'Fixed'
    engine.search_hosts.assert_not_called()


def test_datacenter_not_found(engine, netlink):
    engine.search_hosts.side_effect = lambda query: []
    locator = make_locator(engine, netlink)
    with pytest.raises(locator_mod.LocatorError):
        locator.datacenter()


def test_vm_by_mac_search(engine, netlink):
    locator = make_locator(engine, netlink)
    assert locator.vm_id_by_mac('56:6F:00:00:00:01', 'vnic-1') == 'vm-1'
    engine.search_vms.assert_called_once_with(
        'Vnic.mac=56:6f:00:00:00:01 and datacenter="My DC"'
    )
    # Remembered by vNIC.
    assert locator.vm_id_by_mac('56:6f:00:00:00:01', 'vnic-1') == 'vm-1'
    assert engine.search_vms.call_count == 1
    locator.forget_vm('vm-1')
    assert locator.vm_id_by_mac('56:6f:00:00:00:01', 'vnic-1') == 'vm-1'
    assert engine.search_vms.call_count == 2


def test_vm_by_mac_seeded(engine, netlink):
    locator = make_locator(engine, netlink)
    locator.seed('vm-2', ['56:6F:00:00:00:02'])
    assert locator.vm_id_by_mac('56:6f:00:00:00:02', None) == 'vm-2'
    engine.search_vms.assert_not_called()
    locator.forget_vm('vm-2')
    assert locator.vm_id_by_mac('56:6f:00:00:00:02', None) == 'vm-1'


@pytest.mark.parametrize('count', [0, 2])
def test_vm_by_mac_not_unique(engine, netlink, count):
    engine.search_vms.return_value = [
        types.Vm(id='vm-%d' % i, name='vm%d' % i) for i in range(count)
    ]
    locator = make_locator(engine, netlink)
    assert locator.vm_id_by_mac('56:6f:00:00:00:01', 'vnic-1') is None
    assert locator.vm_id_by_mac('56:6f:00:00:00:01', 'vnic-1') is None
    assert engine.search_vms.call_count == 2


@pytest.mark.parametrize(
    'value, expected',
    [
        ('Default', 'Default'),
        ('10.0.0.1', '10.0.0.1'),
        ('fd00::1', 'fd00::1'),
        ('My DC', '"My DC"'),
        ('a"b', '"a\\"b"'),
    ],
)
def test_search_value(value, expected):
    assert locator_mod.search_value(value) == expected


# RestSource on top of the client.


def test_rest_source_placement_cached(engine):
    from ovirt_ovn_metadata_agent.datasource import rest

    vm = fx.sdk_vm('full')
    engine.vm.return_value = vm
    engine.cluster.return_value = types.Cluster(
        name='Cl', data_center=types.DataCenter(id='dc-1')
    )
    source = rest.RestSource(engine, cache_ttl=30)
    data = source.get(vm.id)
    assert (data.cluster_name, data.datacenter_id, data.datacenter_name) == (
        'Cl',
        'dc-1',
        'My DC',
    )
    source.get(vm.id)
    assert engine.vm.call_count == 1
    source.invalidate(vm.id)
    source.get(vm.id)
    assert engine.vm.call_count == 2
    assert engine.cluster.call_count == 1
    assert engine.datacenter.call_count == 1
