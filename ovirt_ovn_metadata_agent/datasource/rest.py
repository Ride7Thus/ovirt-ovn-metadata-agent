"""VM data from the engine (ovirtsdk4 types)."""

import hashlib
import logging
import threading

from .. import constants as c
from ..engine import enum_value
from ..engine import ref_id
from ..engine.cache import PermanentMap
from ..engine.cache import TTLCache
from . import model

LOG = logging.getLogger(__name__)
# Problems of the JSON fields remembered as logged; the set is cleared
# when full.
LOGGED_MAX = 1024


def _optional(value):
    """Empty strings of the API mean "not set"."""
    return value if value not in ('', None) else None


def _nic_config(nic):
    ip = nic.ip
    ipv6 = nic.ipv6
    prefix = _optional(ipv6.netmask) if ipv6 is not None else None
    try:
        prefix = int(prefix) if prefix is not None else None
    except ValueError:
        prefix = None
    return model.NicConfig(
        name=nic.name,
        on_boot=bool(nic.on_boot),
        boot_protocol=enum_value(nic.boot_protocol),
        ip=_optional(ip.address) if ip is not None else None,
        netmask=_optional(ip.netmask) if ip is not None else None,
        gateway=_optional(ip.gateway) if ip is not None else None,
        ipv6_boot_protocol=enum_value(nic.ipv6_boot_protocol),
        ipv6_address=_optional(ipv6.address) if ipv6 is not None else None,
        ipv6_prefix=prefix,
        ipv6_gateway=_optional(ipv6.gateway) if ipv6 is not None else None,
    )


def _custom_properties(vm):
    result = []
    for prop in vm.custom_properties or []:
        if prop.name:
            result.append((prop.name, prop.value or ''))
    return tuple(result)


def vm_data(
    vm,
    cluster_name=None,
    datacenter_id=None,
    datacenter_name=None,
    ignition_os_types=('rhcos_x64',),
    instance_type=None,
    tags=None,
    json_meta=None,
):
    """VmData of a types.Vm read with all_content; instance_type (name)
    and tags (names) are read separately, json_meta is parsed from the
    VM's fields (see RestSource)."""
    init = vm.initialization
    os_type = vm.os.type if vm.os is not None else None

    def init_attr(name):
        return _optional(getattr(init, name, None)) if init else None

    custom_script = init_attr('custom_script')
    regenerate = init.regenerate_ssh_keys if init is not None else None
    return model.VmData(
        vm_id=vm.id,
        name=vm.name,
        hostname=init_attr('host_name') or vm.name,
        fqdn=_optional(vm.fqdn),
        cluster_name=cluster_name,
        datacenter_id=datacenter_id,
        datacenter_name=datacenter_name,
        template_id=ref_id(vm.template),
        run_once=bool(vm.run_once),
        ssh_keys=model.split_keys(init_attr('authorized_ssh_keys')),
        user_name=init_attr('user_name'),
        timezone=init_attr('timezone'),
        regenerate_ssh_keys=None if regenerate is None else bool(regenerate),
        custom_script=custom_script,
        dns_servers=init_attr('dns_servers'),
        dns_search=init_attr('dns_search'),
        nic_configurations=[
            _nic_config(nic)
            for nic in (init.nic_configurations if init else None) or []
        ],
        cloud_init_network_protocol=enum_value(
            init.cloud_init_network_protocol if init else None
        ),
        is_ignition=model.is_ignition(
            os_type, custom_script, ignition_os_types
        ),
        os_type=os_type,
        instance_type=instance_type,
        custom_properties=_custom_properties(vm),
        tags=None if tags is None else tuple(tags),
        description=_optional(vm.description),
        comment=_optional(vm.comment),
        json_meta=json_meta,
    )


class RestSource(object):
    def __init__(
        self,
        client,
        cache_ttl,
        ignition_os_types=('rhcos_x64',),
        read_tags=False,
        json_fields=(),
    ):
        """client: engine.client.EngineClient; read_tags: also read the
        VM's tags (one more request per VM and cache-ttl); json_fields:
        fields of the VM (constants.META_JSON_FIELDS) parsed into
        VmData.json_meta, a problem logged once per VM, field and text."""
        self.client = client
        self.ignition_os_types = ignition_os_types
        self.read_tags = read_tags
        self.json_fields = tuple(json_fields)
        self._lock = threading.Lock()
        self._logged = set()
        self._vms = TTLCache(cache_ttl)
        self._clusters = PermanentMap()
        self._datacenters = PermanentMap()
        self._instance_types = PermanentMap()

    def get(self, vm_id):
        """VmData of the VM, cached for cache-ttl seconds. Raises
        engine.client.EngineError (NotFound for an unknown VM)."""
        return self._vms.get_or_load(vm_id, lambda: self._load(vm_id))

    def invalidate(self, vm_id):
        self._vms.invalidate(vm_id)

    def run_once(self, vm_id, timeout):
        """run_once of the VM read now within timeout s, bypassing the
        cache."""
        return self.client.vm_run_once(vm_id, timeout)

    def _load(self, vm_id):
        vm = self.client.vm(vm_id)
        cluster_name, dc_id, dc_name = self._placement(ref_id(vm.cluster))
        tags = self.client.vm_tags(vm_id) if self.read_tags else None
        return vm_data(
            vm,
            cluster_name,
            dc_id,
            dc_name,
            self.ignition_os_types,
            instance_type=self._instance_type(ref_id(vm.instance_type)),
            tags=tags,
            json_meta=self._json_meta(vm_id, vm),
        )

    def _json_meta(self, vm_id, vm):
        """The pairs of the JSON fields. A field that cannot be used is
        ignored (no pairs, a warning once): it never fails the VM's data."""
        if not self.json_fields:
            return None
        result = {}
        for field in self.json_fields:
            text = getattr(vm, field, None)
            try:
                pairs, problem = model.json_pairs(text, c.META_RESERVED_PREFIX)
            except Exception as e:  # pylint: disable=broad-except
                pairs, problem = (), 'not usable: %s' % e
            if problem:
                self._warn_once(vm_id, field, text, problem)
            result[field] = pairs
        return result

    def _warn_once(self, vm_id, field, text, problem):
        data = str(text).encode('utf-8', 'surrogatepass')
        digest = hashlib.sha256(data)
        key = (vm_id, field, digest.hexdigest())
        with self._lock:
            if key in self._logged:
                return
            if len(self._logged) >= LOGGED_MAX:
                self._logged.clear()
            self._logged.add(key)
        LOG.warning('VM %s: %s for meta: %s', vm_id, field, problem)

    def _instance_type(self, instance_type_id):
        """Name of an instance type; cached without expiry."""
        if not instance_type_id:
            return None
        name = self._instance_types.get(instance_type_id)
        if name is None:
            name = self.client.instance_type(instance_type_id).name
            self._instance_types.set(instance_type_id, name)
        return name

    def _placement(self, cluster_id):
        """(cluster name, data center id, data center name); cached
        without expiry."""
        if not cluster_id:
            return None, None, None
        cluster = self._clusters.get(cluster_id)
        if cluster is None:
            raw = self.client.cluster(cluster_id)
            cluster = (raw.name, ref_id(raw.data_center))
            self._clusters.set(cluster_id, cluster)
        cluster_name, dc_id = cluster
        dc_name = None
        if dc_id:
            dc_name = self._datacenters.get(dc_id)
            if dc_name is None:
                dc_name = self.client.datacenter(dc_id).name
                self._datacenters.set(dc_id, dc_name)
        return cluster_name, dc_id, dc_name
