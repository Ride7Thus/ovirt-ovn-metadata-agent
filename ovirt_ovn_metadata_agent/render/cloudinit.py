"""Port of the engine's CloudInitHandler.

render() produces what the engine writes to the payload ISO: the engine-style
meta data (hostname, name, public_keys, meta, launch_index,
availability_zone, network-interfaces, network_config), user_data,
network_data and the extra files under openstack/. Unlike the engine it
never adds the runcmd that pins datasource_list to NoCloud and ConfigDrive
(it would stop the guest from using the metadata service), and it adds no
random uuid: the caller sets the instance id.

user_data of a payload ISO is cleaned textually (strip_datasource_lock,
strip_top_level_key): the custom script is appended to the engine's YAML, so
the document may repeat keys and can not be loaded and dumped back without
changing what cloud-init sees.
"""

import logging
import re

import yaml

from .. import constants as c
from . import ignition

LOG = logging.getLogger(__name__)

_TOP_LEVEL_KEY = re.compile(r'^([^\s#:\'"\[\]{}-][^:]*?):(?:\s|$)')


def user_config(vm, root_password=None):
    """The YAML part of the cloud-config user_data (a dict)."""
    user = {}
    if vm.regenerate_ssh_keys is not None:
        user['ssh_deletekeys'] = bool(vm.regenerate_ssh_keys)
    if vm.timezone is not None:
        user['timezone'] = vm.timezone
    if root_password:
        user['password'] = root_password
    if vm.user_name:
        user['user'] = vm.user_name
    user['disable_root'] = False
    user['output'] = {'all': '>> /var/log/cloud-init-output.log'}
    user['chpasswd'] = {'expire': False}
    user['ssh_pwauth'] = True
    return user


def render(vm, root_password=None, ignition_version='2.3.0'):
    """vm: VmData. Returns (meta_data: dict, user_data: str|None,
    network_data: dict|None, files: dict path->bytes); files paths are
    relative to /openstack (content/0000). ignition_version: added to an
    Ignition config without one."""
    meta = {}
    files = {}
    network_data = None

    if vm.hostname:
        meta['hostname'] = vm.hostname
        meta['name'] = vm.hostname
    if vm.ssh_keys:
        meta['public_keys'] = list(vm.ssh_keys)
    if use_openstack_metadata(vm):
        network_data = openstack_network_data(vm) or None
    else:
        interfaces = eni(vm)
        if interfaces:
            meta['network-interfaces'] = interfaces
            meta['network_config'] = {
                'content_path': '/' + c.ENI_CONTENT,
                'path': c.ENI_PATH,
            }
            files[c.ENI_CONTENT] = interfaces.encode('ascii')

    meta['meta'] = {'dsmode': 'local', 'essential': 'false', 'role': 'server'}
    meta['launch_index'] = '0'
    meta['availability_zone'] = 'nova'

    if vm.is_ignition:
        user_data = ignition.render(vm, root_password, ignition_version)
    else:
        user_data = cloud_config(
            user_config(vm, root_password), vm.custom_script
        )
    return meta, user_data, network_data, files


def cloud_config(user, custom_script=None):
    """getUserData(): "#cloud-config", the YAML of user, the custom script
    appended as is."""
    text = ''
    if user:
        text = yaml.safe_dump(
            user, default_flow_style=False, allow_unicode=True
        )
    if custom_script:
        text += custom_script
    if not text.strip():
        return None
    return c.CLOUD_CONFIG_HEADER + text


def use_openstack_metadata(vm):
    """OpenStack metadata is the engine's default network protocol."""
    protocol = vm.cloud_init_network_protocol
    return protocol is None or protocol == c.CLOUD_INIT_PROTOCOL_OPENSTACK


def _split(value):
    return [part for part in (value or '').split(' ') if part]


def _add_dns(vm, network):
    if vm.dns_servers:
        network['dns_nameservers'] = _split(vm.dns_servers)
    if vm.dns_search:
        network['dns_search'] = _split(vm.dns_search)


def _ipv4(nic):
    protocol = nic.boot_protocol or 'none'
    if protocol == 'none':
        return None
    network = {'id': nic.name, 'link': nic.name}
    if protocol == 'dhcp':
        network['type'] = 'ipv4_dhcp'
    elif protocol == 'static':
        if not nic.ip:
            LOG.warning(
                'NIC %s: static IPv4 without address, skipped', nic.name
            )
            return None
        network['type'] = 'ipv4'
        network['ip_address'] = nic.ip
        if nic.netmask:
            network['netmask'] = nic.netmask
        if nic.gateway:
            network['gateway'] = nic.gateway
    else:
        LOG.warning(
            'NIC %s: IPv4 boot protocol %s is not supported, skipped',
            nic.name,
            protocol,
        )
        return None
    return network


def _ipv6(nic):
    protocol = nic.ipv6_boot_protocol or 'none'
    if protocol == 'none':
        return None
    network = {'id': nic.name, 'link': nic.name}
    if protocol == 'dhcp':
        network['type'] = 'ipv6_dhcp'
    elif protocol == 'static':
        if not nic.ipv6_address:
            LOG.warning(
                'NIC %s: static IPv6 without address, skipped', nic.name
            )
            return None
        network['type'] = 'ipv6'
        network['ip_address'] = nic.ipv6_address
        if nic.ipv6_prefix is not None:
            network['netmask'] = str(nic.ipv6_prefix)
        if nic.ipv6_gateway:
            network['gateway'] = nic.ipv6_gateway
    else:
        # autoconf and poly_dhcp_autoconf: the engine refuses them.
        LOG.warning(
            'NIC %s: IPv6 boot protocol %s is not supported, skipped',
            nic.name,
            protocol,
        )
        return None
    return network


def openstack_network_data(vm):
    """VmInitToOpenStackMetadataAdapter.asMap(): links, networks and
    services; {} if there is nothing. The engine rejects NICs not started
    on boot; they are skipped here."""
    links = []
    networks = []
    for nic in vm.nic_configurations or []:
        if not nic.on_boot:
            LOG.warning(
                'VM %s NIC %s: "start on boot" is required for OpenStack '
                'network data, skipped',
                vm.vm_id,
                nic.name,
            )
            continue
        add_link = False
        for network in (_ipv4(nic), _ipv6(nic)):
            if network is not None:
                _add_dns(vm, network)
                networks.append(network)
                add_link = True
        if add_link:
            links.append({'id': nic.name, 'name': nic.name, 'type': 'vif'})
    services = [
        {'type': 'dns', 'address': address}
        for address in _split(vm.dns_servers)
    ]
    data = {}
    if links:
        data['links'] = links
    if networks:
        data['networks'] = networks
    if services:
        data['services'] = services
    return data


def eni(vm):
    """storeNetworkAsEni(): /etc/network/interfaces text (IPv4 only, as in
    the engine), '' if there are no NICs."""
    out = []
    for nic in vm.nic_configurations or []:
        if nic.on_boot:
            out.append('auto %s\n' % nic.name)
        out.append(
            'iface %s inet %s\n' % (nic.name, nic.boot_protocol or 'none')
        )
        if nic.ip:
            out.append('  address %s\n' % nic.ip)
        if nic.netmask:
            out.append('  netmask %s\n' % nic.netmask)
        if nic.gateway:
            out.append('  gateway %s\n' % nic.gateway)
        if vm.dns_servers is not None:
            out.append('  dns-nameservers %s\n' % vm.dns_servers)
        if vm.dns_search is not None:
            out.append('  dns-search %s\n' % vm.dns_search)
    return ''.join(out)


# Textual cleaning of a cloud-config document.


def is_cloud_config(user_data):
    return bool(user_data) and user_data.startswith(
        c.CLOUD_CONFIG_HEADER.strip()
    )


def _continues_block(line):
    """A line inside the value of a top-level key: blank, indented, or an
    item of a block sequence written at column 0 (as the engine does)."""
    if not line.strip():
        return True
    if line[0] in ' \t':
        return True
    return line.startswith('-') and not line.startswith('---')


def top_level_blocks(lines):
    """[(key, start, end)] of the top-level keys of a block mapping: the
    key line and its value lines, trailing blank lines excluded."""
    blocks = []
    i = 0
    while i < len(lines):
        match = _TOP_LEVEL_KEY.match(lines[i])
        if not match:
            i += 1
            continue
        end = i + 1
        while end < len(lines) and _continues_block(lines[end]):
            end += 1
        while end > i + 1 and not lines[end - 1].strip():
            end -= 1
        blocks.append((match.group(1).strip(), i, end))
        i = end
    return blocks


def _sequence_items(lines):
    """Split the value lines of a block sequence into (head, [item lines])
    by the "- " markers at the indentation of the first one."""
    head = []
    items = []
    indent = None
    for line in lines:
        stripped = line.lstrip()
        this_indent = len(line) - len(stripped)
        is_marker = stripped == '-' or stripped.startswith('- ')
        if is_marker and (indent is None or this_indent == indent):
            indent = this_indent
            items.append([line])
        elif items:
            items[-1].append(line)
        else:
            head.append(line)
    return head, items


def _is_datasource_lock(item_lines):
    text = '\n'.join(item_lines)
    return 'datasource_list' in text and 'NoCloud' in text


def strip_datasource_lock(user_data):
    """user_data without the runcmd items that rewrite datasource_list
    (the engine's "datasource_list: [NoCloud, ConfigDrive]" command); a
    runcmd left empty is removed. Everything else is kept as is."""
    if not is_cloud_config(user_data):
        return user_data
    lines = user_data.split('\n')
    for key, start, end in reversed(top_level_blocks(lines)):
        if key != 'runcmd' or lines[start].split(':', 1)[1].strip():
            continue
        head, items = _sequence_items(lines[start + 1 : end])
        kept = [item for item in items if not _is_datasource_lock(item)]
        if len(kept) == len(items):
            continue
        if kept:
            body = head + [line for item in kept for line in item]
            lines[start + 1 : end] = body
        else:
            del lines[start:end]
    return '\n'.join(lines)


def strip_top_level_key(user_data, key):
    """user_data without every top-level entry of key."""
    if not is_cloud_config(user_data):
        return user_data
    lines = user_data.split('\n')
    for name, start, end in reversed(top_level_blocks(lines)):
        if name == key:
            del lines[start:end]
    return '\n'.join(lines)


def top_level_value(user_data, key):
    """The value of the last top-level key entry (cloud-init uses the last
    one), parsed alone; None if absent or unparsable."""
    if not is_cloud_config(user_data):
        return None
    lines = user_data.split('\n')
    value = None
    for name, start, end in top_level_blocks(lines):
        if name != key:
            continue
        try:
            parsed = yaml.safe_load('\n'.join(lines[start:end]))
        except yaml.YAMLError:
            continue
        if isinstance(parsed, dict):
            value = parsed.get(key)
    return value
