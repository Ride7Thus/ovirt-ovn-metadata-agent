"""EC2 metadata tree, as Nova serves it.

A tree is a dict: a dict value is a directory, other values are leaves.
Directory listings name the entries one per line, directories with a
trailing "/". public-keys is listed the EC2 way, "<index>=<name>".

Keys appear from the EC2 API version that introduced them
(constants.EC2_KEY_SINCE, the rules of Nova's get_ec2_metadata()); latest
is the last version. public-ipv4 is not served: there are no public
addresses.
"""

from .. import constants as c

LATEST = c.METADATA_LATEST


def versions():
    return list(c.EC2_VERSIONS) + [LATEST]


def is_version(version):
    return version in c.EC2_VERSIONS or version == LATEST


def has_key(version, key):
    """True if the meta-data key exists in the EC2 version."""
    since = c.EC2_KEY_SINCE.get(key)
    if since is None:
        return True
    if version == LATEST:
        version = c.EC2_VERSIONS[-1]
    return c.EC2_VERSIONS.index(version) >= c.EC2_VERSIONS.index(since)


class PublicKeys(dict):
    """public-keys/: {index: {"openssh-key": key}}, listed as
    "<index>=key-<index>"."""


def instance_tags(meta):
    """tags/instance/: the pairs of [METADATA] meta-sources (see
    render.openstack.vm_meta); keys that are not a single path element are
    left out."""
    return dict(
        (key, value)
        for key, value in meta.items()
        if key and '/' not in key and key not in ('.', '..')
    )


# Every key tree() may serve in some version, and public-ipv4 (an AWS key
# not served here): EC2 providers may not add or change them.
BUILTIN_KEYS = frozenset(
    (
        'instance-id',
        'ami-id',
        'ami-launch-index',
        'ami-manifest-path',
        'hostname',
        'local-hostname',
        'public-hostname',
        'placement',
        'reservation-id',
        'security-groups',
        'instance-type',
        'block-device-mapping',
        'instance-action',
        'local-ipv4',
        'public-ipv4',
        'public-keys',
        'tags',
    )
)


def tree(md, vm=None, local_ipv4=None, version=LATEST, tags=None):
    """The meta-data tree of a VM in an EC2 version from its OpenStack
    meta_data (see render.openstack.meta_data). tags: the instance tags
    ({key: value}) if [METADATA] ec2-instance-tags is on, else None."""
    uuid = md['uuid']
    hostname = md.get('hostname') or ''
    keys = PublicKeys()
    for i, key in enumerate(item['data'] for item in md.get('keys', [])):
        keys[str(i)] = {'openssh-key': key}
    result = {
        'instance-id': uuid,
        'ami-id': (vm.template_id if vm else None) or '',
        'ami-launch-index': '0',
        'ami-manifest-path': 'none',
        'hostname': hostname,
        'local-hostname': hostname,
        'public-hostname': hostname,
        'placement': {'availability-zone': md.get('availability_zone', '')},
        'reservation-id': 'r-' + uuid.replace('-', '')[:8],
        'security-groups': 'default',
        'instance-type': (vm.instance_type if vm else None)
        or c.EC2_DEFAULT_INSTANCE_TYPE,
        'block-device-mapping': dict(c.EC2_BLOCK_DEVICE_MAPPING),
        'instance-action': 'none',
    }
    if local_ipv4:
        result['local-ipv4'] = local_ipv4
    if keys:
        result['public-keys'] = keys
    if tags is not None:
        result['tags'] = {'instance': dict(tags)}
    return dict(
        (key, value) for key, value in result.items() if has_key(version, key)
    )


def listing(node):
    lines = []
    for name in sorted(node, key=_sort_key):
        if isinstance(node, PublicKeys):
            lines.append('%s=key-%s' % (name, name))
        elif isinstance(node[name], dict):
            lines.append(name + '/')
        else:
            lines.append(name)
    return '\n'.join(lines)


def _sort_key(name):
    return (0, int(name), '') if name.isdigit() else (1, 0, name)


def lookup(root, parts, directory=False):
    """The text at path parts (list of names) of the tree: a leaf value or
    a directory listing; None if there is no such path, or if directory
    (the path ended with "/") and it is a leaf."""
    node = root
    for part in parts:
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    if isinstance(node, dict):
        return listing(node)
    if directory and parts:
        return None
    if isinstance(node, (list, tuple)):
        return '\n'.join(node)
    return str(node)
