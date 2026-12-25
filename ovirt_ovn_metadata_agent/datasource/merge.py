"""What a VM gets: the engine REST data and the payload ISO combined by
[METADATA] payload-mode.

| payload-mode | payload on this start | engine | result                     |
|--------------|-----------------------|--------|----------------------------|
| off          | -                     | yes    | REST                       |
| merge        | no                    | yes    | REST                       |
| merge        | yes, run_once=false   | yes    | REST + root password of    |
|              |                       |        | the payload                |
| merge        | yes, run_once=true    | yes    | payload                    |
| prefer       | yes                   | any    | payload                    |
| merge/prefer | yes                   | no     | payload                    |
| any          | no                    | no     | Unavailable (503)          |

Always: the instance id is the VM id (or a per-boot one), the datasource
lock is cut out of payload user_data, the root password is only given
inside its window, and user-data-mode=first-boot hides user_data on starts
without a payload. [METADATA] user-data-template replaces the cloud-config
user_data of the REST render only (not the payload, not Ignition).
"""

import collections
import logging

from ..engine.client import EngineError
from ..render import RenderError
from ..render import cloudinit
from ..render import ignition
from ..render import openstack
from . import payload as payload_mod

LOG = logging.getLogger(__name__)

VmView = collections.namedtuple(
    'VmView',
    'meta_data user_data network_data extra_files vm user_data_error vm_id',
)
# user_data_error: the RenderError of [METADATA] user-data-template; only
# user_data fails (500), the other documents are served. vm_id: the oVirt
# VM id (meta_data uuid is a boot id with instance-id-mode=per-boot).
VmView.__new__.__defaults__ = (None, None)


class Unavailable(Exception):
    """Neither the engine nor a payload copy can give the VM data."""


def password_allowed(cfg, vmstate, vm_id):
    exposure = cfg.metadata.root_password_exposure
    if exposure == 'always':
        return True
    if exposure == 'never':
        return False
    age = vmstate.age(vm_id)
    return age is not None and age < cfg.metadata.root_password_window


def instance_id(cfg, start, vm_id):
    if cfg.metadata.instance_id_mode == 'per-boot' and start is not None:
        return start.boot_id
    return vm_id


def _from_payload(payload):
    user_data = payload.user_data
    if cloudinit.is_cloud_config(user_data):
        user_data = cloudinit.strip_datasource_lock(user_data)
    return (
        dict(payload.meta_data),
        user_data,
        payload.network_data,
        dict(payload.files),
    )


def _strip_password(user_data, vm):
    if not user_data:
        return user_data
    if cloudinit.is_cloud_config(user_data):
        return cloudinit.strip_top_level_key(user_data, 'password')
    return ignition.strip_password(user_data, vm.user_name if vm else None)


def build_vm_view(
    vm_id, rest_source, payload_store, vmstate, cfg, template=None
):
    """Returns VmView(meta_data, user_data, network_data, extra_files, vm)
    or raises Unavailable (-> 503). meta_data is the OpenStack
    meta_data.json without random_seed; vm is the VmData or None if the
    engine did not answer. template: [METADATA] user-data-template
    (render.template.UserDataTemplate) for the REST render."""
    mode = cfg.metadata.payload_mode
    start = vmstate.get(vm_id)
    payload = None
    if mode != 'off' and start is not None and start.payload:
        payload = payload_store.load(vm_id)

    vm = None
    if not (mode == 'prefer' and payload is not None):
        try:
            vm = rest_source.get(vm_id)
        except EngineError as e:
            if payload is None:
                raise Unavailable('VM %s: engine: %s' % (vm_id, e))
            LOG.warning('VM %s: engine: %s; using the payload copy', vm_id, e)

    allowed = password_allowed(cfg, vmstate, vm_id)
    user_data_error = None
    if payload is not None and (vm is None or mode == 'prefer' or vm.run_once):
        ci_meta, user_data, network_data, files = _from_payload(payload)
        source = 'payload'
    else:
        root_password = None
        if payload is not None and allowed:
            root_password = payload_mod.root_password(payload, vm.user_name)
        ci_meta, user_data, network_data, files = cloudinit.render(
            vm, root_password, cfg.metadata.ignition_version
        )
        source = 'rest+password' if root_password else 'rest'
        if template is not None and not vm.is_ignition:
            try:
                user_data = template.render(
                    vm,
                    cloudinit.user_config(vm, root_password),
                    vm.custom_script,
                    root_password,
                )
            except RenderError as e:
                user_data, user_data_error = None, e
            source += '+template'

    if not allowed:
        user_data = _strip_password(user_data, vm)
    if cfg.metadata.user_data_mode == 'first-boot' and not (
        start is not None and start.payload
    ):
        user_data = user_data_error = None

    meta_data = openstack.meta_data(
        ci_meta,
        instance_id(cfg, start, vm_id),
        vm,
        cfg.metadata.availability_zone,
        cfg.metadata.meta_sources,
    )
    LOG.debug('VM %s: data from %s', vm_id, source)
    return VmView(
        meta_data, user_data, network_data, files, vm, user_data_error, vm_id
    )
