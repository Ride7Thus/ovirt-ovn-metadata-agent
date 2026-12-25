#!/usr/libexec/platform-python
#
# vdsm before_vm_start hook of ovirt-ovn-metadata-agent.
#
# Asks the agent over its control socket whether the VM has a NIC in an
# OVN network with the metadata service. If so, marks the VM as an
# OpenStack instance in its SMBIOS data (cloud-init then uses the metadata
# service) and removes the payload ISO, which the agent has copied, from
# its CD-ROM. Any failure leaves the domain XML unchanged: the VM then
# starts the old way, with the ISO.
#
# Custom property ovn_metadata: auto (default), on, off.

import json
import os
import socket
import sys
import traceback

# Without the agent package there is no agent to ask: the hook then does
# nothing. constants has no dependencies outside the standard library.
try:
    from ovirt_ovn_metadata_agent import constants as c
except ImportError:  # pragma: no cover
    c = None


def log(message):
    sys.stderr.write('ovirt_ovn_metadata: %s\n' % message)


def control_socket():
    """Path of the agent's control socket: the environment (tests), else
    state-dir of the agent's configuration."""
    path = os.environ.get(c.HOOK_SOCKET_ENV)
    if path:
        return path
    state_dir = c.DEFAULT_STATE_DIR
    try:
        # pylint: disable=import-outside-toplevel
        from ovirt_ovn_metadata_agent import config

        cfg = config.load(config.default_paths(c.MAIN_CONF_FILE))
        state_dir = cfg.default.state_dir
    except Exception as e:  # pylint: disable=broad-except
        log(
            'can not read the agent configuration (%s), using %s'
            % (e, state_dir)
        )
    return os.path.join(state_dir, c.CONTROL_SOCKET)


def _children(node, tag):
    return [
        child
        for child in node.childNodes
        if child.nodeType == child.ELEMENT_NODE and child.tagName == tag
    ]


def _first(node, tag):
    found = _children(node, tag)
    return found[0] if found else None


def _devices(domxml):
    domain = domxml.documentElement
    return _first(domain, 'devices')


def vm_id(domxml):
    node = _first(domxml.documentElement, 'uuid')
    return node.firstChild.nodeValue.strip() if node is not None else None


def arch(domxml):
    os_node = _first(domxml.documentElement, 'os')
    type_node = _first(os_node, 'type') if os_node is not None else None
    return type_node.getAttribute('arch') if type_node is not None else ''


def macs(domxml):
    result = []
    devices = _devices(domxml)
    if devices is None:
        return result
    for interface in _children(devices, 'interface'):
        mac = _first(interface, 'mac')
        if mac is not None and mac.getAttribute('address'):
            result.append(mac.getAttribute('address').lower())
    return result


def is_payload_path(path):
    return path.startswith(c.VDSM_PAYLOAD_DIRS) or path.startswith(
        c.VDSM_PAYLOAD_PLACEHOLDER
    )


def payload_source(domxml):
    """(disk, source) of the CD-ROM holding the payload ISO, or None."""
    devices = _devices(domxml)
    if devices is None:
        return None
    for disk in _children(devices, 'disk'):
        if disk.getAttribute('device') != 'cdrom':
            continue
        source = _first(disk, 'source')
        if source is not None and is_payload_path(source.getAttribute('file')):
            return disk, source
    return None


def set_dmi(domxml, field):
    """Mark the VM as OpenStack Compute in sysinfo: the chassis asset tag
    (field=asset) or the system product (field=product). False if the
    domain has no smbios sysinfo."""
    domain = domxml.documentElement
    sysinfo = None
    for node in _children(domain, 'sysinfo'):
        if node.getAttribute('type') == 'smbios':
            sysinfo = node
    if sysinfo is None:
        return False
    if field == 'product':
        system = _first(sysinfo, 'system')
        if system is None:
            system = domxml.createElement('system')
            sysinfo.insertBefore(system, sysinfo.firstChild)
        _set_entry(domxml, system, 'product')
        return True
    chassis = _first(sysinfo, 'chassis')
    if chassis is None:
        chassis = domxml.createElement('chassis')
        sysinfo.appendChild(chassis)
    _set_entry(domxml, chassis, 'asset')
    return True


def _set_entry(domxml, parent, name):
    for entry in _children(parent, 'entry'):
        if entry.getAttribute('name') == name:
            while entry.firstChild is not None:
                entry.removeChild(entry.firstChild)
            entry.appendChild(domxml.createTextNode(c.DMI_VALUE))
            return
    entry = domxml.createElement('entry')
    entry.setAttribute('name', name)
    entry.appendChild(domxml.createTextNode(c.DMI_VALUE))
    parent.appendChild(entry)


def ask_agent(request, path=None, timeout=None):
    """One request on the control socket; the decoded answer. Raises
    OSError or ValueError."""
    path = path or control_socket()
    timeout = c.HOOK_TIMEOUT if timeout is None else timeout
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(path)
        sock.sendall((json.dumps(request) + '\n').encode('utf-8'))
        data = b''
        while not data.endswith(b'\n'):
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
    finally:
        sock.close()
    return json.loads(data.decode('utf-8'))


def process(domxml, mode='auto', ask=ask_agent):
    """Change domxml in place as the agent says. True if it was changed."""
    if mode == 'off':
        return False
    if arch(domxml) not in c.X86_ARCHS:
        return False
    vm = vm_id(domxml)
    payload = payload_source(domxml)
    request = {
        'op': c.OP_VM_START,
        'vm_id': vm,
        'macs': macs(domxml),
        'payload_iso': payload[1].getAttribute('file') if payload else None,
    }
    try:
        answer = ask(request)
    except (OSError, ValueError) as e:
        log('VM %s: agent not available (%s), VM starts unchanged' % (vm, e))
        return False
    if not isinstance(answer, dict) or not answer.get('metadata'):
        if mode == 'on':
            log(
                'VM %s: ovn_metadata=on but the agent did not enable '
                'metadata: %s' % (vm, answer)
            )
        return False
    if not set_dmi(domxml, answer.get('dmi_field', 'asset')):
        log('VM %s: no smbios sysinfo in the domain, unchanged' % vm)
        return False
    if answer.get('eject_iso') and payload is not None:
        # Leave the CD-ROM empty the way engine describes an empty one:
        # <source file="" startupPolicy="optional">. Without the <source>
        # element vdsm can not restore the VM from hibernation (and take it
        # in by migration): it updates every disk's <source> from its
        # device objects and fails on a disk that has none.
        payload[1].setAttribute('file', '')
    return True


def main():
    if c is None:
        return
    import hooking  # pylint: disable=import-error,import-outside-toplevel

    mode = os.environ.get(c.HOOK_MODE_PROPERTY, 'auto').strip().lower()
    mode = mode or 'auto'
    if mode not in c.HOOK_MODES:
        log('unknown %s=%s, using auto' % (c.HOOK_MODE_PROPERTY, mode))
        mode = 'auto'
    if mode == 'off':
        return
    domxml = hooking.read_domxml()
    if process(domxml, mode):
        hooking.write_domxml(domxml)


if __name__ == '__main__':
    try:
        main()
    except Exception:  # pylint: disable=broad-except
        log(traceback.format_exc())
    sys.exit(0)
