"""The reconciler: brings netns and haproxy processes to what OVN SB says.

One thread. A pass runs after a SB change (debounced) or every
resync-interval seconds, and earlier when a delayed action (a haproxy
restart with backoff, a teardown after the grace period) is due.

Desired networks: those with a metadata port, and in provision-mode
local-vms only those with a VM port bound to this chassis. Actual networks:
the ovnmeta-* namespaces and the haproxy pid files. A network no longer
desired is removed after teardown-grace seconds. While the SB replica is not
available nothing is torn down.
"""

import json
import logging
import os
import threading
import time

from .. import constants
from .. import utils
from ..ovn import sb as sb_mod
from . import netns as netns_mod

LOG = logging.getLogger(__name__)

STATUS_FILE = constants.STATUS_FILE


class _Restarts(object):
    """Restart backoff of the haproxy of one network."""

    def __init__(self):
        self.count = 0
        self.last_start = None
        self.next_try = 0.0


class Reconciler(object):
    def __init__(
        self,
        cfg,
        sb,
        ovs,
        haproxy,
        chassis_name,
        bridge,
        netns=netns_mod,
        clock=time.monotonic,
    ):
        self.cfg = cfg
        self.sb = sb
        self.ovs = ovs
        self.haproxy = haproxy
        self.chassis_name = chassis_name
        self.bridge = bridge
        self.netns = netns
        self.clock = clock
        self.grace = cfg.default.teardown_grace
        self.resync_interval = cfg.default.resync_interval
        self.provision_all = cfg.default.provision_mode == 'all'
        self.debounce = cfg.default.sync_debounce
        self.backoff_max = cfg.default.restart_backoff_max
        self.stable_after = cfg.default.restart_stable_after
        self._unneeded_since = {}
        self._restarts = {}
        self._wakeup = threading.Event()
        self._stopped = threading.Event()
        self._thread = None
        self.last_pass = None
        # vm_gc(local_macs): called on each pass with the MACs of the VM
        # ports bound to this chassis, to drop data of VMs that left.
        self.vm_gc = None

    def trigger(self):
        """Request a pass; called from SB events."""
        self._wakeup.set()

    def start(self):
        self._thread = threading.Thread(
            target=self._loop, name='reconciler', daemon=True
        )
        self._thread.start()

    def stop(self):
        self._stopped.set()
        self._wakeup.set()
        if self._thread is not None:
            self._thread.join(timeout=30)

    def adopt_all(self):
        """Before the first pass: take over the running haproxy processes."""
        adopted = []
        for network_id in self.haproxy.running_networks():
            try:
                if self.haproxy.adopt(network_id):
                    adopted.append(network_id)
            except Exception:  # pylint: disable=broad-except
                LOG.exception('Adopting haproxy of %s failed', network_id)
        return adopted

    def _loop(self):
        next_wait = 0
        while not self._stopped.is_set():
            if self._wakeup.wait(next_wait):
                if self._stopped.wait(self.debounce):
                    break
            self._wakeup.clear()
            if self._stopped.is_set():
                break
            try:
                self.sync_once()
            except Exception:  # pylint: disable=broad-except
                LOG.exception('Reconciler pass failed')
            next_wait = self._next_wait()

    def _next_wait(self):
        now = self.clock()
        deadlines = [now + self.resync_interval]
        deadlines += [t + self.grace for t in self._unneeded_since.values()]
        deadlines += [
            r.next_try for r in self._restarts.values() if r.next_try > now
        ]
        return max(0.5, min(deadlines) - now)

    def desired(self):
        """{network_id: MetadataPort} of the networks to serve. Raises
        sb.NotReady while the SB replica is unavailable."""
        ports = self.sb.metadata_ports()
        if self.provision_all:
            return ports
        local = self.sb.local_vif_networks(self.chassis_name)
        return {n: p for n, p in ports.items() if n in local}

    def actual(self):
        return set(self.netns.network_namespaces()) | set(
            self.haproxy.running_networks()
        )

    def sync_once(self):
        """One reconciliation pass. Returns False if it was skipped because
        SB is not available."""
        try:
            desired = self.desired()
        except sb_mod.NotReady as e:
            LOG.info('Skipping reconciliation: %s', e)
            self._write_status(None)
            return False
        actual = self.actual()
        now = self.clock()

        for network_id in sorted(desired):
            self._unneeded_since.pop(network_id, None)
            try:
                self._provision(desired[network_id], now)
            except Exception:  # pylint: disable=broad-except
                LOG.exception('Provisioning network %s failed', network_id)

        for network_id in sorted(actual - set(desired)):
            since = self._unneeded_since.setdefault(network_id, now)
            if now - since < self.grace:
                continue
            try:
                self._teardown(network_id)
                self._unneeded_since.pop(network_id, None)
            except Exception:  # pylint: disable=broad-except
                LOG.exception('Removing network %s failed', network_id)

        for network_id in list(self._unneeded_since):
            if network_id not in actual or network_id in desired:
                self._unneeded_since.pop(network_id, None)
        for network_id in list(self._restarts):
            if network_id not in desired:
                del self._restarts[network_id]

        try:
            self._remove_orphan_ports()
        except Exception:  # pylint: disable=broad-except
            LOG.exception('Removing orphan OVS ports failed')
        if self.vm_gc is not None:
            try:
                self.vm_gc(self.sb.local_vif_macs(self.chassis_name))
            except Exception:  # pylint: disable=broad-except
                LOG.exception('Removing data of departed VMs failed')
        self.last_pass = time.time()
        self._write_status(desired)
        return True

    def _provision(self, port, now):
        network_id = port.network_id
        new_ns = self.netns.ensure(
            network_id, port.mac, port.cidrs, port.mtu, self.ovs, self.bridge
        )
        restarts = self._restarts.setdefault(network_id, _Restarts())
        if new_ns and self.haproxy.is_running(network_id):
            LOG.warning(
                'netns of network %s was recreated, restarting its haproxy',
                network_id,
            )
            self.haproxy.stop(network_id)
        if self.haproxy.is_running(network_id):
            if self.haproxy.keystore.has(network_id):
                if (
                    restarts.last_start is not None
                    and now - restarts.last_start >= self.stable_after
                ):
                    restarts.count = 0
                return
            LOG.warning(
                'haproxy of network %s runs with an unknown key, restarting',
                network_id,
            )
        if now < restarts.next_try:
            LOG.debug(
                'haproxy of %s: next start in %.0f s',
                network_id,
                restarts.next_try - now,
            )
            return
        if restarts.last_start is not None:
            LOG.warning('haproxy of network %s is not running', network_id)
        restarts.count += 1
        restarts.last_start = now
        restarts.next_try = now + min(
            self.backoff_max, 2 ** (restarts.count - 1)
        )
        self.haproxy.start(network_id)

    def _teardown(self, network_id):
        LOG.info('Network %s is no longer needed, removing it', network_id)
        self.haproxy.stop(network_id)
        self.netns.remove(network_id, self.ovs)

    def _remove_orphan_ports(self):
        expected = {
            self.netns.veth_names(n)[0]
            for n in self.netns.network_namespaces()
        }
        for name in self.ovs.list_ports(self.bridge, netns_mod.VETH_PREFIX):
            if netns_mod.VETH_RE.match(name) and name not in expected:
                LOG.info('Removing orphan OVS port %s', name)
                self.ovs.del_port(name)

    def _write_status(self, desired):
        """status.json for the status command."""
        status = {
            'time': time.time(),
            'chassis': self.chassis_name,
            'sb_connected': self.sb.is_connected(),
            'desired': sorted(desired) if desired is not None else None,
            'pending_teardown': {
                n: round(self.grace - (self.clock() - t))
                for n, t in self._unneeded_since.items()
            },
        }
        try:
            utils.atomic_write(
                os.path.join(self.cfg.default.state_dir, STATUS_FILE),
                json.dumps(status, indent=2, sort_keys=True) + '\n',
                0o644,
            )
        except OSError:
            LOG.debug('Can not write the status file', exc_info=True)
