"""VM data the renderers work on, independent of where it came from.

VmData mirrors the engine's VmInit (the "Initial Run" settings) plus what
metadata needs about the VM itself. NicConfig is one VmInitNetwork.
"""

import collections
import json

VmData = collections.namedtuple(
    'VmData',
    [
        'vm_id',
        'name',
        'hostname',
        'fqdn',
        'cluster_name',
        'datacenter_id',
        'datacenter_name',
        'template_id',
        'run_once',
        'ssh_keys',
        'user_name',
        'timezone',
        'regenerate_ssh_keys',
        'custom_script',
        'dns_servers',
        'dns_search',
        'nic_configurations',
        'cloud_init_network_protocol',
        'is_ignition',
        'os_type',
        # Name of the VM's instance type, None if it has none.
        'instance_type',
        # ((name, value), ...) of the VM's custom properties.
        'custom_properties',
        # Names of the VM's tags; None if they were not read
        # ([METADATA] meta-sources without "tags").
        'tags',
        # The VM's description and comment as the engine has them.
        'description',
        'comment',
        # {field: ((key, value), ...)} of the JSON fields of
        # [METADATA] meta-sources (see json_pairs); None if none was read.
        'json_meta',
    ],
)
# Python 3.6 namedtuple has no defaults argument.
VmData.__new__.__defaults__ = (None, (), None, None, None, None)

NicConfig = collections.namedtuple(
    'NicConfig',
    [
        'name',
        'on_boot',
        'boot_protocol',
        'ip',
        'netmask',
        'gateway',
        'ipv6_boot_protocol',
        'ipv6_address',
        'ipv6_prefix',
        'ipv6_gateway',
    ],
)


def is_ignition(os_type, custom_script, ignition_os_types=('rhcos_x64',)):
    """The engine renders Ignition for OS types whose osinfo vmInitType is
    ignition ([METADATA] ignition-os-types). Other OS types are treated as
    Ignition too when the custom script is a JSON object with an "ignition"
    key."""
    if os_type in ignition_os_types:
        return True
    if not custom_script or not custom_script.lstrip().startswith('{'):
        return False
    try:
        parsed = json.loads(custom_script)
    except ValueError:
        return False
    return isinstance(parsed, dict) and 'ignition' in parsed


def json_pairs(text, reserved_prefix):
    """(pairs, problem) of a VM field holding a JSON object of strings
    ([METADATA] meta-sources description, comment). pairs: ((key, value),
    ...) in the order of the object; problem: why the field or some of its
    keys were left out, None if nothing was. Empty keys, values that are
    not strings and keys starting with reserved_prefix (any case) are left
    out. Text that does not start with "{" (free text) gives ((), None);
    text that is not a valid JSON object gives () and the problem."""
    if not isinstance(text, str) or not text.lstrip().startswith('{'):
        return (), None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as e:
        return (), 'not a JSON object: %s' % e
    if not isinstance(data, dict):
        return (), 'not a JSON object'
    pairs = []
    dropped = []
    for key, value in data.items():
        if (
            not key
            or not isinstance(value, str)
            or key.lower().startswith(reserved_prefix)
        ):
            dropped.append(key)
        else:
            pairs.append((key, value))
    problem = None
    if dropped:
        problem = (
            'keys left out (empty, value not a string or reserved %s): %s'
            % (reserved_prefix, ', '.join(repr(k) for k in sorted(dropped)))
        )
    return tuple(pairs), problem


def split_keys(text):
    """SSH keys of authorized_ssh_keys: one per line, empty lines and
    #-comments dropped."""
    keys = []
    for line in (text or '').splitlines():
        line = line.strip()
        if line and not line.startswith('#'):
            keys.append(line)
    return keys
