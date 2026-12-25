import os
import stat

from ovirt_ovn_metadata_agent.control import vmstate

from .metadata_env import Clock

VM1 = '11111111-1111-4111-8111-111111111111'
VM2 = '22222222-2222-4222-8222-222222222222'
MAC1 = '56:6f:00:00:00:01'
MAC2 = '56:6f:00:00:00:02'


def test_start_and_age():
    clock = Clock()
    vms = vmstate.VmState(clock=clock)
    assert vms.get(VM1) is None and vms.age(VM1) is None
    record = vms.start(VM1, payload=True, macs=['56:6F:00:00:00:01'])
    assert record.payload and record.macs == (MAC1,)
    clock.now += 42
    assert vms.age(VM1) == 42
    again = vms.start(VM1, payload=False)
    assert again.boot_id != record.boot_id
    assert vms.age(VM1) == 0


def test_persisted(tmpdir):
    path = str(tmpdir.join('vmstate.json'))
    clock = Clock()
    vms = vmstate.VmState(path, clock=clock)
    record = vms.start(VM1, payload=True, macs=[MAC1])
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    reloaded = vmstate.VmState(path, clock=clock)
    assert reloaded.get(VM1) == record
    reloaded.discard(VM1)
    assert vmstate.VmState(path).vm_ids() == set()


def test_unreadable_file(tmpdir):
    path = tmpdir.join('vmstate.json')
    path.write('{broken')
    assert vmstate.VmState(str(path)).vm_ids() == set()
    path.write(
        '{"%s": {"started_at": "x"}, "%s": {"started_at": 1, '
        '"payload": false, "boot_id": "b"}}' % (VM1, VM2)
    )
    vms = vmstate.VmState(str(path))
    assert vms.vm_ids() == {VM2}
    assert vms.get(VM2).macs == ()


def test_gone_after_grace():
    clock = Clock()
    vms = vmstate.VmState(clock=clock)
    vms.start(VM1, payload=True, macs=[MAC1])
    vms.start(VM2, payload=True, macs=[MAC2])
    # VM1's port shows up; VM2's never does.
    assert vms.gone({MAC1}, grace=60) == []
    clock.now += 59
    assert vms.gone({MAC1}, grace=60) == []
    clock.now += 1
    assert vms.gone({MAC1}, grace=60) == [VM2]
    assert vms.vm_ids() == {VM1}
    # VM1 stops: counted from the first pass that misses it.
    clock.now += 1000
    assert vms.gone(set(), grace=60) == []
    clock.now += 30
    assert vms.gone({MAC1}, grace=60) == []
    clock.now += 30
    assert vms.gone(set(), grace=60) == []
    clock.now += 60
    assert vms.gone(set(), grace=60) == [VM1]


def test_restart_resets_missing():
    clock = Clock()
    vms = vmstate.VmState(clock=clock)
    vms.start(VM1, payload=False, macs=[MAC1])
    clock.now += 50
    assert vms.gone(set(), grace=60) == []
    vms.start(VM1, payload=False, macs=[MAC1])
    clock.now += 50
    assert vms.gone(set(), grace=60) == []
