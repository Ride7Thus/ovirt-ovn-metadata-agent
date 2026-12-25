"""Control socket for the vdsm before_vm_start hook.

One JSON line in, one JSON line out, then the connection is closed:

  {"op": "vm_start", "vm_id": "<uuid>", "macs": ["56:6f:..."],
   "payload_iso": "/run/vdsm/payload/<vm_id>.img" | null}
  {"metadata": true, "eject_iso": true, "dmi_field": "asset"}

The hook gives up after 2 s and then leaves the VM as it is, so the answer
is sent within DEADLINE of the request.
"""

import json
import logging
import socketserver
import time

from .. import constants as c
from .. import utils
from ..engine.client import EngineError
from ..ovn import sb as sb_mod

LOG = logging.getLogger(__name__)


def _no_metadata():
    return {'metadata': False}


def _budget(limit, received, now):
    """Seconds left for a step limited to limit s, so that the answer is
    written within CONTROL_DEADLINE of the request."""
    left = c.CONTROL_DEADLINE - c.CONTROL_ANSWER_MARGIN - (now - received)
    return min(limit, left)


class Control(object):
    def __init__(
        self,
        cfg,
        sb,
        payload_store,
        vmstate,
        locator,
        rest_source,
        clock=time.monotonic,
    ):
        self.cfg = cfg
        self.sb = sb
        self.payload_store = payload_store
        self.vmstate = vmstate
        self.locator = locator
        self.rest_source = rest_source
        self.clock = clock

    def handle(self, request, received=None):
        """The answer (dict) to a request (dict)."""
        received = self.clock() if received is None else received
        if not isinstance(request, dict) or request.get('op') != c.OP_VM_START:
            return {'error': 'unknown op'}
        vm_id = request.get('vm_id')
        macs = request.get('macs')
        payload_iso = request.get('payload_iso')
        if (
            not utils.is_uuid(vm_id)
            or not isinstance(macs, list)
            or not all(isinstance(m, str) for m in macs)
            or not (payload_iso is None or isinstance(payload_iso, str))
        ):
            return {'error': 'invalid request'}
        return self.vm_start(vm_id, macs, payload_iso, received)

    def _ports(self, vm_id, macs):
        try:
            return self.sb.find_vifs_by_macs(macs)
        except sb_mod.NotReady as e:
            LOG.warning('VM %s start: %s', vm_id, e)
            return []

    def vm_start(self, vm_id, macs, payload_iso, received):
        ports = self._ports(vm_id, macs)
        if not ports:
            LOG.info('VM %s start: no NIC in a metadata network', vm_id)
            return _no_metadata()
        eject = self.cfg.hook.cloud_init_iso == 'eject'
        answer = {
            'metadata': True,
            'eject_iso': False,
            'dmi_field': self.cfg.hook.dmi_field,
        }
        captured = False
        if self.cfg.metadata.payload_mode == 'off':
            self.payload_store.discard(vm_id)
            if payload_iso and self._is_run_once(vm_id, received):
                return _no_metadata()
            answer['eject_iso'] = eject
        elif payload_iso:
            # The copy runs in the agent (pycdlib) and takes milliseconds;
            # it is skipped if the deadline is already near.
            budget = _budget(c.PAYLOAD_COPY_BUDGET, received, self.clock())
            captured = budget > 0 and self.payload_store.capture(
                vm_id, payload_iso
            )
            answer['eject_iso'] = eject and captured
        else:
            self.payload_store.discard(vm_id)
        port_macs = sorted(set(port.mac for _, port in ports))
        self.vmstate.start(vm_id, payload=captured, macs=port_macs)
        self.locator.seed(vm_id, port_macs)
        self.rest_source.invalidate(vm_id)
        LOG.info(
            'VM %s start: metadata network %s, payload %s, eject ISO %s',
            vm_id,
            ', '.join(sorted(set(n for n, _ in ports))),
            'copied' if captured else ('none' if not payload_iso else 'kept'),
            answer['eject_iso'],
        )
        return answer

    def _is_run_once(self, vm_id, received):
        """payload-mode=off: a Run Once VM keeps its ISO. An engine error
        counts as Run Once (the VM then starts the old way)."""
        budget = _budget(c.RUN_ONCE_BUDGET, received, self.clock())
        if budget <= 0:
            return True
        try:
            run_once = self.rest_source.run_once(vm_id, timeout=budget)
        except EngineError as e:
            LOG.warning('VM %s start: engine: %s; ISO kept', vm_id, e)
            return True
        if run_once:
            LOG.info('VM %s start: Run Once, ISO kept', vm_id)
        return run_once


class ControlHandler(socketserver.StreamRequestHandler):
    timeout = c.CONTROL_READ_TIMEOUT

    def handle(self):
        received = self.server.control.clock()
        try:
            line = self.rfile.readline(c.CONTROL_MAX_REQUEST)
            request = json.loads(line.decode('utf-8'))
        except (OSError, ValueError) as e:
            LOG.warning('Control socket: bad request: %s', e)
            answer = {'error': 'bad request'}
        else:
            try:
                answer = self.server.control.handle(request, received)
            except Exception:  # pylint: disable=broad-except
                LOG.exception('Control request failed')
                answer = {'error': 'internal error'}
        try:
            self.wfile.write((json.dumps(answer) + '\n').encode('utf-8'))
        except OSError as e:
            LOG.warning('Control socket: can not answer: %s', e)


class ControlServer(
    socketserver.ThreadingMixIn, socketserver.UnixStreamServer
):
    daemon_threads = True

    def __init__(self, path, control, group=None):
        self.control = control
        utils.remove_file(path)
        super().__init__(path, ControlHandler)
        utils.set_owner(path, c.SOCKET_MODE, group)
