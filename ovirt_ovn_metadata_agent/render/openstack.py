"""OpenStack metadata documents in the form Nova serves them."""

import base64
import os

from .. import constants as c

LATEST = c.METADATA_LATEST
FILES = c.OPENSTACK_FILES


def versions(today):
    """Versions released up to today (datetime.date), then latest."""
    iso_today = today.isoformat()
    return [v for v in c.OPENSTACK_VERSIONS if v <= iso_today] + [LATEST]


def is_version(version, today):
    return version in versions(today)


def availability_zone(mode, vm):
    """[METADATA] availability-zone: cluster, datacenter or a literal."""
    if mode == 'cluster':
        return (vm.cluster_name if vm else None) or 'nova'
    if mode == 'datacenter':
        return (vm.datacenter_name if vm else None) or 'nova'
    return mode


def public_keys(ci_meta):
    """SSH keys of an engine-style meta data: a list (engine) or a
    {name: key} object (Nova)."""
    keys = ci_meta.get('public_keys') or []
    if isinstance(keys, dict):
        return [keys[name] for name in sorted(keys)]
    return list(keys)


def vm_meta(vm, sources):
    """[METADATA] meta-sources: string pairs from the VM's custom
    properties ("custom-properties"), its tags ("tags": ovirt-tags = the
    names, sorted, comma separated) and the JSON objects of its description
    and comment ("description", "comment": VmData.json_meta); {} without a
    VM. Sources are applied in the order given: of equal keys the later
    source wins."""
    result = {}
    if vm is None:
        return result
    for source in sources:
        if source == 'custom-properties':
            for name, value in vm.custom_properties or ():
                result[str(name)] = str(value)
        elif source == 'tags':
            if vm.tags:
                result[c.META_TAGS_KEY] = ','.join(sorted(vm.tags))
        elif source in c.META_JSON_FIELDS:
            result.update((vm.json_meta or {}).get(source, ()))
    return result


def meta_data(ci_meta, uuid, vm=None, az_mode='cluster', meta_sources=()):
    """meta_data.json without random_seed (added per request by
    with_random_seed). ci_meta: the engine-style meta data of
    render.cloudinit or of a payload ISO; vm: VmData if the engine
    answered. meta: the VM's pairs (vm_meta), then the engine's keys
    (dsmode, essential, role), which are never overridden."""
    meta = vm_meta(vm, meta_sources)
    meta.update(ci_meta.get('meta') or {})
    md = {
        'uuid': uuid,
        'name': (vm.name if vm else None) or ci_meta.get('name'),
        'hostname': ci_meta.get('hostname') or (vm.hostname if vm else None),
        'launch_index': 0,
        'availability_zone': availability_zone(az_mode, vm),
        'meta': meta,
    }
    keys = public_keys(ci_meta)
    md['public_keys'] = dict(('key-%d' % i, key) for i, key in enumerate(keys))
    md['keys'] = [
        {'name': 'key-%d' % i, 'type': 'ssh', 'data': key}
        for i, key in enumerate(keys)
    ]
    if vm is not None and vm.datacenter_id:
        md['project_id'] = vm.datacenter_id
    if ci_meta.get('files'):
        md['files'] = ci_meta['files']
    if ci_meta.get('network_config'):
        md['network_config'] = ci_meta['network_config']
    return md


def with_random_seed(md):
    result = dict(md)
    seed = os.urandom(c.RANDOM_SEED_BYTES)
    result['random_seed'] = base64.b64encode(seed).decode('ascii')
    return result
