"""A VM of the golden fixtures behind the metadata code: REST data from
vm.xml, the payload copy from payload.img.gz, start records with a fake
clock."""

from ovirt_ovn_metadata_agent.control import vmstate
from ovirt_ovn_metadata_agent.datasource import payload
from ovirt_ovn_metadata_agent.engine.client import EngineError

from . import engine_fixtures as fx
from .fakes import make_config

VM_ID = '74511157-0c46-4e88-b589-a9634b4b0cd1'


class Clock(object):
    def __init__(self, now=1000000.0):
        self.now = now

    def __call__(self):
        return self.now


class FakeRest(object):
    """RestSource returning the VmData of a fixture scenario."""

    def __init__(self, scenario, **placement):
        self.vm = fx.vm_data(scenario, **placement)
        self.down = False
        self.calls = 0
        self.run_once_answer = False
        self.invalidated = []

    def get(self, vm_id):
        self.calls += 1
        if self.down:
            raise EngineError('engine down', 503)
        return self.vm._replace(vm_id=vm_id)

    def invalidate(self, vm_id):
        self.invalidated.append(vm_id)

    def run_once(self, vm_id, timeout):
        if isinstance(self.run_once_answer, Exception):
            raise self.run_once_answer
        return self.run_once_answer


class Env(object):
    def __init__(self, tmpdir, scenario='full', **cfg):
        self.tmpdir = tmpdir
        self.scenario = scenario
        self.cfg = make_config(str(tmpdir), **cfg)
        self.clock = Clock()
        self.rest = FakeRest(
            scenario,
            cluster_name='Cluster',
            datacenter_id='dc-id',
            datacenter_name='DC',
        )
        self.payloads = payload.PayloadStore(str(tmpdir))
        self.vms = vmstate.VmState(clock=self.clock)

    def start(self, with_payload=True, scenario=None):
        """The hook reported a start of the VM, with the payload ISO of
        scenario (default: the env's) captured or not."""
        captured = False
        if with_payload:
            image = fx.payload_image(scenario or self.scenario, self.tmpdir)
            captured = self.payloads.capture(VM_ID, image)
            assert captured
        else:
            self.payloads.discard(VM_ID)
        return self.vms.start(VM_ID, captured, macs=['56:6f:00:00:00:01'])
