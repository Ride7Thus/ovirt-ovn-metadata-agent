import io
import logging
import os
import stat

import pycdlib
import pytest

from ovirt_ovn_metadata_agent.datasource import payload

from . import engine_fixtures as fx

VM_ID = '74511157-0c46-4e88-b589-a9634b4b0cd1'
META = b'{"uuid": "u", "hostname": "h"}'


def make_iso(path, files, rock_ridge=True):
    """An ISO like vdsm's (mkisofs -R -J). files: {rr path: bytes};
    directories are created as needed."""
    iso = pycdlib.PyCdlib()
    kwargs = {'joliet': 3}
    if rock_ridge:
        kwargs['rock_ridge'] = '1.09'
    iso.new(interchange_level=4, **kwargs)
    made = set()
    for name, data in sorted(files.items()):
        parts = name.strip('/').split('/')
        for depth in range(1, len(parts)):
            directory = '/' + '/'.join(parts[:depth])
            if directory in made:
                continue
            made.add(directory)
            extra = {'joliet_path': directory}
            if rock_ridge:
                extra['rr_name'] = parts[depth - 1]
            iso.add_directory(directory.upper(), **extra)
        extra = {'joliet_path': '/' + '/'.join(parts)}
        if rock_ridge:
            extra['rr_name'] = parts[-1]
        iso.add_fp(
            io.BytesIO(data),
            len(data),
            '/' + '/'.join(parts).upper() + ';1',
            **extra
        )
    iso.write(path)
    iso.close()
    return path


@pytest.fixture
def store(tmpdir):
    return payload.PayloadStore(str(tmpdir.join('state')))


@pytest.mark.parametrize('scenario', fx.ALL)
def test_capture_engine_iso(store, tmpdir, scenario):
    image = fx.payload_image(scenario, tmpdir)
    assert store.capture(VM_ID, image)
    loaded = store.load(VM_ID)
    assert loaded.meta_data == fx.iso_json(scenario, 'latest/meta_data.json')
    assert loaded.user_data == fx.iso_file(scenario, 'latest/user_data')
    assert loaded.network_data == fx.iso_json(
        scenario, 'latest/network_data.json'
    )
    assert loaded.files == fx.iso_content(scenario)


def test_capture_modes(store, tmpdir):
    assert store.capture(VM_ID, fx.payload_image('static-eni', tmpdir))
    base = os.path.join(store.root, VM_ID)
    assert stat.S_IMODE(os.stat(store.root).st_mode) == 0o700
    for dirpath, dirnames, filenames in os.walk(base):
        assert stat.S_IMODE(os.stat(dirpath).st_mode) == 0o700
        for name in filenames:
            mode = os.stat(os.path.join(dirpath, name)).st_mode
            assert stat.S_IMODE(mode) == 0o600


def test_capture_nested_files(store, tmpdir):
    iso = make_iso(
        str(tmpdir.join('p.img')),
        {
            '/openstack/latest/meta_data.json': META,
            '/openstack/latest/user_data': b'#cloud-config\n',
            '/openstack/content/0000': b'auto eth0\n',
            '/openstack/content/0001': b'x',
        },
    )
    assert store.capture(VM_ID, iso)
    loaded = store.load(VM_ID)
    assert loaded.meta_data == {'uuid': 'u', 'hostname': 'h'}
    assert loaded.files == {
        'content/0000': b'auto eth0\n',
        'content/0001': b'x',
    }
    assert loaded.network_data is None


def test_capture_replaces_previous_copy(store, tmpdir):
    first = make_iso(
        str(tmpdir.join('1.img')),
        {
            '/openstack/latest/meta_data.json': META,
            '/openstack/content/0000': b'old',
        },
    )
    second = make_iso(
        str(tmpdir.join('2.img')),
        {'/openstack/latest/meta_data.json': b'{"uuid": "v"}'},
    )
    assert store.capture(VM_ID, first)
    assert store.capture(VM_ID, second)
    loaded = store.load(VM_ID)
    assert loaded.meta_data == {'uuid': 'v'}
    assert loaded.files == {}
    assert os.listdir(store.root) == [VM_ID]


@pytest.mark.parametrize(
    'files, rock_ridge',
    [
        ({'/openstack/latest/user_data': b'x'}, True),
        ({'/openstack/latest/meta_data.json': META}, False),
    ],
    ids=['no-meta-data', 'no-rock-ridge'],
)
def test_capture_failure_drops_old_copy(store, tmpdir, files, rock_ridge):
    good = make_iso(
        str(tmpdir.join('good.img')),
        {'/openstack/latest/meta_data.json': META},
    )
    bad = make_iso(str(tmpdir.join('bad.img')), files, rock_ridge)
    assert store.capture(VM_ID, good)
    assert not store.capture(VM_ID, bad)
    assert not store.has(VM_ID)
    assert os.listdir(store.root) == []


def test_capture_missing_or_garbage_file(store, tmpdir):
    assert not store.capture(VM_ID, str(tmpdir.join('missing.img')))
    garbage = tmpdir.join('garbage.img')
    garbage.write_binary(b'\0' * 100000)
    assert not store.capture(VM_ID, str(garbage))
    assert os.listdir(store.root) == []


def test_extract_size_limit(tmpdir):
    iso = make_iso(
        str(tmpdir.join('big.img')),
        {'/a': b'1' * 3000, '/b': b'2' * 3000},
    )
    target = tmpdir.mkdir('out')
    with pytest.raises(ValueError):
        payload.extract_iso(iso, str(target), max_bytes=5000)
    payload.extract_iso(iso, str(tmpdir.mkdir('ok')), max_bytes=6000)


@pytest.mark.parametrize('name', ['', '.', '..', 'a/b', 'a\0'])
def test_safe_name(name):
    with pytest.raises(ValueError):
        payload._safe_name(name)


def test_invalid_vm_id(store):
    with pytest.raises(ValueError):
        store.capture('../etc', '/dev/null')
    with pytest.raises(ValueError):
        store.load('../etc')


def test_load_missing_and_broken(store):
    assert store.load(VM_ID) is None
    latest = os.path.join(store.root, VM_ID, 'openstack', 'latest')
    os.makedirs(latest)
    with open(os.path.join(latest, 'meta_data.json'), 'w') as f:
        f.write('{broken')
    assert store.load(VM_ID) is None


def test_discard_and_vm_ids(store, tmpdir):
    assert store.vm_ids() == set()
    assert store.capture(VM_ID, fx.payload_image('basic', tmpdir))
    os.makedirs(os.path.join(store.root, 'not-a-vm'))
    assert store.vm_ids() == {VM_ID}
    store.discard(VM_ID)
    store.discard(VM_ID)
    assert store.vm_ids() == set()


def test_root_password(store, tmpdir):
    for scenario in ('full', 'ignition', 'runonce'):
        assert store.capture(VM_ID, fx.payload_image(scenario, tmpdir))
        loaded = store.load(VM_ID)
        assert payload.root_password(loaded) == 'secret', scenario
    assert store.capture(VM_ID, fx.payload_image('basic', tmpdir))
    assert payload.root_password(store.load(VM_ID)) is None
    assert payload.root_password(None) is None


def test_no_password_in_log(store, tmpdir, caplog):
    caplog.set_level(logging.DEBUG)
    assert store.capture(VM_ID, fx.payload_image('full', tmpdir))
    store.load(VM_ID)
    bad = make_iso(
        str(tmpdir.join('bad.img')),
        {'/openstack/latest/user_data': b'password: Xq7-pw-Zr9\n'},
    )
    store.capture(VM_ID, bad)
    assert 'Xq7-pw-Zr9' not in caplog.text
    assert 'password: secret' not in caplog.text
