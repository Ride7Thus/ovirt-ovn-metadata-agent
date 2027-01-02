"""Command line: run | cleanup | status.

run      the service; SIGTERM stops it but leaves haproxy processes and
         namespaces in place, so a restart does not interrupt metadata.
cleanup  stop every haproxy, remove every ovnmeta-* and ovnsvc-* netns and
         ovm* and ovp* port.
status   networks, their netns and haproxy, the service proxies and their
         targets, and the SB link as last seen by the running agent.
"""

import argparse
import json
import logging
import os
import signal
import socket
import sys
import threading
import time

from . import config
from . import constants
from . import utils
from .control import server as control
from .control import vmstate
from .datasource import payload
from .datasource import rest
from .engine import client as engine_client
from .engine import locator as locator_mod
from .haproxy import keys
from .haproxy import manager as haproxy_mod
from .haproxy import service as service_mod
from .metadata import api
from .metadata import identity
from .metadata import server as server_mod
from .network import netns
from .network import reconciler as reconciler_mod
from .ovn import ovs
from .ovn import sb

LOG = logging.getLogger('ovirt_ovn_metadata_agent')


def _local_ovs(cfg):
    return ovs.LocalOvs(cfg.ovn.ovs_db, timeout=cfg.ovn.ovs_timeout)


def _ssl_files(cfg):
    return sb.SslFiles(
        private_key=cfg.ovn.ovn_sb_private_key,
        certificate=cfg.ovn.ovn_sb_certificate,
        ca_cert=cfg.ovn.ovn_sb_ca_cert,
    )


def _vm_gc(payload_store, vms, locator, grace):
    def collect(local_macs):
        """Drop the data of VMs whose ports left this chassis for longer
        than teardown-grace."""
        for vm_id in vms.gone(local_macs, grace):
            LOG.info('VM %s left this host', vm_id)
            payload_store.discard(vm_id)
            locator.forget_vm(vm_id)

    return collect


def _detect_datacenter(locator):
    """Find this host's data center at startup, so that a configuration
    problem shows up in the log at once; requests retry it later."""
    try:
        LOG.info('Data center: %s', locator.datacenter())
    except (locator_mod.LocatorError, engine_client.EngineError) as e:
        LOG.error('Can not determine the data center of this host: %s', e)


def cmd_run(cfg):
    if not cfg.engine.url:
        LOG.error('[ENGINE] url is not set')
        return 2
    utils.ensure_dir(
        cfg.default.state_dir,
        constants.STATE_DIR_MODE,
        group=cfg.haproxy.group,
    )
    local_ovs = _local_ovs(cfg)
    chassis_name = local_ovs.chassis_name()
    bridge = cfg.ovn.integration_bridge or local_ovs.integration_bridge()
    remote = cfg.ovn.ovn_sb_remote or local_ovs.sb_remote()
    if not remote:
        LOG.error(
            'No OVN SB address: set [OVN] ovn-sb-remote or '
            'Open_vSwitch external_ids:ovn-remote'
        )
        return 1
    LOG.info(
        'Starting: chassis %s, bridge %s, SB %s, provision-mode %s',
        chassis_name,
        bridge,
        remote,
        cfg.default.provision_mode,
    )
    for name, target in _service_targets(cfg):
        LOG.info(
            'Service proxy %s: %s', name, service_mod.format_target(target)
        )

    keystore = keys.KeyStore()
    haproxy = haproxy_mod.HaproxyManager(cfg, keystore)
    monitor = sb.SouthboundMonitor(
        remote,
        _ssl_files(cfg),
        on_change=None,
        timeout=cfg.ovn.sb_timeout,
        retry_max=cfg.ovn.sb_retry_max,
    )
    reconciler = reconciler_mod.Reconciler(
        cfg,
        monitor,
        local_ovs,
        haproxy,
        chassis_name,
        bridge,
        service_mod.ServiceProxyManager(cfg),
    )
    monitor.on_change = reconciler.trigger

    for label, adopted in reconciler.adopt_all().items():
        if adopted:
            LOG.info(
                'Adopted haproxy of %d network(s), %s', len(adopted), label
            )

    client = engine_client.EngineClient(
        cfg.engine.url,
        cfg.engine.ca_file,
        cfg.engine.user,
        cfg.engine.password_file,
        timeout=cfg.engine.timeout,
        retries=cfg.engine.retries,
    )
    locator = locator_mod.Locator(
        client, cfg.engine.datacenter, cfg.engine.mgmt_interface
    )
    rest_source = rest.RestSource(
        client,
        cfg.engine.cache_ttl,
        cfg.metadata.ignition_os_types,
        read_tags='tags' in cfg.metadata.meta_sources,
        json_fields=[
            source
            for source in constants.META_JSON_FIELDS
            if source in cfg.metadata.meta_sources
        ],
    )
    payload_store = payload.PayloadStore(cfg.default.state_dir)
    vms = vmstate.VmState(
        os.path.join(cfg.default.state_dir, constants.VMSTATE_FILE)
    )
    # Copies of VMs without a start record (lost state file) are stale.
    for vm_id in payload_store.vm_ids() - vms.vm_ids():
        payload_store.discard(vm_id)
    reconciler.vm_gc = _vm_gc(
        payload_store, vms, locator, cfg.default.teardown_grace
    )
    metadata_api = api.MetadataApi(
        cfg,
        locator,
        rest_source,
        payload_store,
        vms,
        debug=cfg.default.log_level == 'DEBUG',
    )
    control_server = control.ControlServer(
        os.path.join(cfg.default.state_dir, constants.CONTROL_SOCKET),
        control.Control(
            cfg, monitor, payload_store, vms, locator, rest_source
        ),
        group=cfg.hook.control_socket_group,
    )

    resolver = identity.IdentityResolver(monitor, chassis_name)
    http = server_mod.MetadataServer(
        haproxy.socket_path,
        keystore,
        resolver,
        metadata_api,
        group=cfg.haproxy.group,
    )
    servers = (http, control_server)
    for name, srv in zip(('http', 'control'), servers):
        threading.Thread(
            target=srv.serve_forever, name=name, daemon=True
        ).start()
    monitor.start()
    reconciler.start()
    threading.Thread(
        target=_detect_datacenter, args=(locator,), name='dc', daemon=True
    ).start()

    stopping = threading.Event()

    def on_signal(signum, _frame):
        LOG.info('Signal %d received, stopping', signum)
        stopping.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    while not stopping.wait(3600):
        pass

    for srv in servers:
        srv.shutdown()
        srv.server_close()
    reconciler.stop()
    monitor.stop()
    LOG.info('Stopped; haproxy processes and namespaces are left running')
    return 0


def _kinds(cfg):
    """(namespaces, haproxy processes) of metadata and the service proxy."""
    return (
        (netns.METADATA, haproxy_mod.HaproxyManager(cfg, keys.KeyStore())),
        (netns.SERVICE, service_mod.ServiceProxyManager(cfg)),
    )


def cmd_cleanup(cfg):
    local_ovs = _local_ovs(cfg)
    bridge = cfg.ovn.integration_bridge or local_ovs.integration_bridge()
    failed = False
    for namespaces, haproxy in _kinds(cfg):
        networks = set(haproxy.running_networks()) | set(
            namespaces.network_namespaces()
        )
        for network_id in sorted(networks):
            name = namespaces.ns_name(network_id)
            try:
                haproxy.stop(network_id)
                namespaces.remove(network_id, local_ovs)
                print('removed %s' % name)
            except Exception as e:  # pylint: disable=broad-except
                failed = True
                print('failed to remove %s: %s' % (name, e), file=sys.stderr)
        for name in namespaces.ovs_ports(local_ovs, bridge):
            local_ovs.del_port(name)
            print('removed OVS port %s' % name)
    return 1 if failed else 0


def _read_status(state_dir):
    try:
        with open(os.path.join(state_dir, constants.STATUS_FILE)) as f:
            return json.load(f)
    except (IOError, OSError, ValueError):
        return None


def _service_targets(cfg):
    """(name, (ip, port)) of every target of the service proxy."""
    scfg = cfg.service_proxy
    targets = [('target', scfg.target)] if scfg.target is not None else []
    return targets + [
        ('SNI %s' % name, target) for name, target in scfg.sni_targets
    ]


def _target_state(target):
    """Whether this host can connect to the service proxy target now."""
    try:
        socket.create_connection(
            target, timeout=constants.SERVICE_TARGET_TIMEOUT
        ).close()
    except OSError as e:
        return 'NOT reachable (%s)' % e
    return 'reachable'


def _print_networks(namespaces, haproxy, status, networks, notes_of=None):
    """status: desired and pending_teardown of one kind, {} if unknown;
    notes_of(network_id): more notes."""
    desired = set(status.get('desired') or [])
    pending = status.get('pending_teardown') or {}
    row = '%-36s  %-5s  %-8s  %-5s  %s'
    print(row % ('NETWORK', 'NETNS', 'HAPROXY', 'ALIVE', 'NOTE'))
    for network_id in networks:
        pid = haproxy.pid(network_id)
        pid_file = haproxy.pid_from_file(network_id)
        notes = notes_of(network_id) if notes_of is not None else []
        if network_id not in desired and status:
            notes.append('not needed')
        if network_id in pending:
            notes.append('teardown in %s s' % pending[network_id])
        print(
            row
            % (
                network_id,
                'yes' if network_id in namespaces else 'no',
                pid_file if pid_file is not None else '-',
                'yes' if pid is not None else 'no',
                ', '.join(notes),
            )
        )


def _networks(namespaces, haproxy, status):
    """(network ids with a netns, all networks of one kind)."""
    existing = set(namespaces.network_namespaces())
    every = existing | set(haproxy.running_networks())
    return existing, sorted(every | set(status.get('desired') or []))


def _print_service_proxy(targets, namespaces, haproxy, status):
    """Nothing on a host without targets and without service proxies."""
    existing, networks = _networks(namespaces, haproxy, status)
    if not targets and not networks:
        return
    print()
    if not targets:
        print(
            'service proxy: off, neither target nor sni-targets is set in '
            '[SERVICE_PROXY]'
        )
    for name, target in targets:
        print(
            'service proxy: %s %s %s'
            % (name, service_mod.format_target(target), _target_state(target))
        )

    def notes_of(network_id):
        settings = haproxy.settings(network_id)
        if not settings:
            return []
        return [
            'port %s to %s'
            % (
                settings.get('tcp-port'),
                service_mod.describe_targets(settings),
            )
        ]

    _print_networks(existing, haproxy, status, networks, notes_of)


def cmd_status(cfg):
    metadata, service = _kinds(cfg)
    status = _read_status(cfg.default.state_dir) or {}
    if status:
        age = time.time() - status.get('time', 0)
        print(
            'agent: chassis %s, SB %s, last pass %.0f s ago'
            % (
                status.get('chassis'),
                'connected' if status.get('sb_connected') else 'NOT connected',
                age,
            )
        )
    else:
        print('agent: no status file (agent not running?)')
    print()
    existing, networks = _networks(*metadata, status=status)
    _print_networks(existing, metadata[1], status, networks)
    _print_service_proxy(
        _service_targets(cfg),
        *service,
        status=status.get('service_proxy') or {}
    )
    return 0


COMMANDS = {'run': cmd_run, 'cleanup': cmd_cleanup, 'status': cmd_status}


def parse_args(argv):
    parser = argparse.ArgumentParser(prog='ovirt-ovn-metadata-agent')
    parser.add_argument(
        '--config',
        default=config.MAIN_FILE,
        help='main configuration file; conf.d/*.conf next to it are read '
        'too (default: %(default)s)',
    )
    parser.add_argument('command', choices=sorted(COMMANDS))
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    utils.setup_logging()
    try:
        cfg = config.load(config.default_paths(args.config))
    except config.ConfigError as e:
        LOG.error('Configuration error: %s', e)
        return 2
    utils.setup_logging(cfg.default.log_level)
    utils.set_command_timeout(cfg.default.command_timeout)
    if args.command == 'status':
        logging.getLogger().setLevel(logging.WARNING)
    return COMMANDS[args.command](cfg)


if __name__ == '__main__':
    sys.exit(main())
