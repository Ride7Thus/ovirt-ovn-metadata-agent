"""Fixed names and values of the agent.

Everything here is part of a contract (with ovirt-provider-ovn, OVN,
haproxy, the vdsm hook or the guests) or a data
format, so it is not configurable. Operational settings (timeouts, retries,
paths an administrator may move) are options of config.SCHEMA instead.

The vdsm hook imports this module too: keep it free of imports outside the
standard library.
"""

import os

# Configuration files.
CONF_DIR = '/etc/ovirt-ovn-metadata-agent'
# Files other packages install for the agent (drop-ins).
LIB_DIR = '/usr/lib/ovirt-ovn-metadata-agent'
MAIN_CONF_FILE = os.path.join(CONF_DIR, 'ovirt-ovn-metadata-agent.conf')
DEFAULT_STATE_DIR = '/run/ovirt-ovn-metadata-agent'

# Files in the state directory.
STATE_DIR_MODE = 0o750
METADATA_SOCKET = 'metadata.sock'
CONTROL_SOCKET = 'control.sock'
SOCKET_MODE = 0o660
STATUS_FILE = 'status.json'
VMSTATE_FILE = 'vmstate.json'
PAYLOAD_DIR = 'payload'
HAPROXY_CONF_SUFFIX = '.conf'
HAPROXY_PID_SUFFIX = '.pid'
HAPROXY_CONF_MODE = 0o640

# Package files.
PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_HAPROXY_TEMPLATE = os.path.join(
    PACKAGE_DIR, 'templates', 'haproxy.cfg.j2'
)
SERVICE_PROXY_TEMPLATE = os.path.join(
    PACKAGE_DIR, 'templates', 'service-proxy.cfg.j2'
)

# Host side of a metadata network.
NETNS_PREFIX = 'ovnmeta-'
VETH_PREFIX = 'ovm'
VETH_ID_LENGTH = 10
METADATA_IP = '169.254.169.254'
METADATA_ADDRESS = METADATA_IP + '/32'
METADATA_PORT = 80
# Wait for the MAC of a client without a neighbor entry; the request waits.
ARP_PROBE_TIMEOUT = 1.0

# Host side of the service proxy of a network.
SERVICE_NETNS_PREFIX = 'ovnsvc-'
SERVICE_VETH_PREFIX = 'ovp'
# <prefix><network id>.conf and .pid in the state directory.
SERVICE_FILE_PREFIX = 'ovnsvc-'
# Holds the number of the listening socket haproxy inherits.
SERVICE_FD_ENV = 'SERVICE_FD'
SERVICE_LISTEN_BACKLOG = 128
# The first haproxy known to have srvtcpka-idle, -intvl and -cnt (el8 has
# 1.8, el9 2.4 or newer).
HAPROXY_TCPKA_VERSION = (2, 4)
# status: wait for a connection to the target.
SERVICE_TARGET_TIMEOUT = 3.0

# Local OVS database.
OVS_SCHEMA = 'Open_vSwitch'
OVS_TABLES = ('Open_vSwitch', 'Bridge', 'Port', 'Interface')
OVS_EXT_ID_SYSTEM_ID = 'system-id'
OVS_EXT_ID_OVN_REMOTE = 'ovn-remote'
OVS_EXT_ID_OVN_BRIDGE = 'ovn-bridge'
OVS_EXT_ID_IFACE_ID = 'iface-id'
DEFAULT_INTEGRATION_BRIDGE = 'br-int'

# OVN Southbound, as written by ovirt-provider-ovn and ovn-northd.
SB_SCHEMA = 'OVN_Southbound'
SB_TABLES = ('Chassis', 'Port_Binding', 'Datapath_Binding')
METADATA_PORT_PREFIX = 'ovnmeta-'
SERVICE_PORT_PREFIX = 'ovnsvc-'
PORT_TYPE_LOCALPORT = 'localport'
PORT_TYPE_VIF = ''
DP_EXT_ID_LOGICAL_SWITCH = 'logical-switch'
EXT_ID_NETWORK_ID = 'ovirt_network_id'
EXT_ID_METADATA_CIDRS = 'ovirt_metadata_cidrs'
EXT_ID_SERVICE_CIDRS = 'ovirt_service_proxy_cidrs'
EXT_ID_SERVICE_PORT = 'ovirt_service_proxy_port'
EXT_ID_MTU = 'ovirt_mtu'
EXT_ID_DEVICE_ID = 'ovirt_device_id'

# Headers haproxy sets on the requests it forwards to the agent.
HEADER_NETWORK_ID = 'X-oVirt-Network-ID'
HEADER_IP = 'X-oVirt-IP'
HEADER_KEY = 'X-oVirt-Metadata-Key'
HEADERS = (HEADER_NETWORK_ID, HEADER_IP, HEADER_KEY)
KEY_BYTES = 32

# Control protocol of the vdsm hook (control.sock).
HOOK_TIMEOUT = 2.0
# The agent answers within this time of the request, before the hook
# gives up; the payload copy and the Run Once query get at most:
CONTROL_DEADLINE = 1.8
CONTROL_ANSWER_MARGIN = 0.1
PAYLOAD_COPY_BUDGET = 1.5
RUN_ONCE_BUDGET = 1.0
CONTROL_READ_TIMEOUT = 1.0
CONTROL_MAX_REQUEST = 65536
OP_VM_START = 'vm_start'
DMI_VALUE = 'OpenStack Compute'
DMI_FIELDS = ('asset', 'product')
HOOK_MODE_PROPERTY = 'ovn_metadata'
HOOK_MODES = ('auto', 'on', 'off')
HOOK_SOCKET_ENV = 'OVIRT_OVN_METADATA_CONTROL_SOCKET'
VDSM_PAYLOAD_DIRS = ('/var/run/vdsm/payload/', '/run/vdsm/payload/')
VDSM_PAYLOAD_PLACEHOLDER = 'PAYLOAD'
X86_ARCHS = ('x86_64', 'i686')

# Engine REST API.
ENGINE_SSO_TOKEN_PATH = '/sso/oauth/token'
ENGINE_SSO_SCOPE = 'ovirt-app-api'
ENGINE_API_PATH = '/api/'
ENGINE_ALL_CONTENT = {'All-Content': 'true'}
CLOUD_INIT_PROTOCOL_OPENSTACK = 'openstack_metadata'

# Metadata formats.
METADATA_LATEST = 'latest'
# Nova's versions (nova/api/metadata/base.py).
OPENSTACK_VERSIONS = (
    '2012-08-10',
    '2013-04-04',
    '2013-10-17',
    '2015-10-15',
    '2016-06-30',
    '2016-10-06',
    '2017-02-22',
    '2018-08-27',
    '2020-10-14',
    '2025-04-04',
)
OPENSTACK_FILES = (
    'meta_data.json',
    'network_data.json',
    'user_data',
    'vendor_data.json',
    'vendor_data2.json',
)
EC2_VERSIONS = (
    '1.0',
    '2007-01-19',
    '2007-03-01',
    '2007-08-29',
    '2007-10-10',
    '2007-12-15',
    '2008-02-01',
    '2008-09-01',
    '2009-04-04',
)
RANDOM_SEED_BYTES = 512
# EC2 meta-data keys and the first version serving them
# (get_ec2_metadata() of nova/api/metadata/base.py); keys not listed are
# served in every version.
EC2_KEY_SINCE = {
    'local-hostname': '2007-01-19',
    'public-hostname': '2007-01-19',
    'instance-type': '2007-08-29',
    'block-device-mapping': '2007-12-15',
    'placement': '2008-02-01',
    'instance-action': '2008-09-01',
    # Not in Nova; [METADATA] ec2-instance-tags.
    'tags': '2009-04-04',
}
EC2_BLOCK_DEVICE_MAPPING = {'ami': 'vda', 'root': '/dev/vda'}
EC2_DEFAULT_INSTANCE_TYPE = 'custom'
# IMDSv2 (AWS): PUT /latest/api/token, then the token in a GET header.
IMDS_TOKEN_PATH = ('latest', 'api', 'token')
IMDS_TOKEN_HEADER = 'X-aws-ec2-metadata-token'
IMDS_TTL_HEADER = 'X-aws-ec2-metadata-token-ttl-seconds'
IMDS_TTL_MIN = 1
IMDS_TTL_MAX = 21600
IMDS_SECRET_BYTES = 32
FORWARDED_FOR_HEADER = 'X-Forwarded-For'
# A PUT body is read and dropped; larger ones are refused.
MAX_REQUEST_BODY = 4096
# meta of meta_data.json from the VM ([METADATA] meta-sources).
META_SOURCES = ('custom-properties', 'tags', 'description', 'comment')
META_TAGS_KEY = 'ovirt-tags'
# Sources that are a field of the VM holding a JSON object of strings,
# {"key": "value", ...}. Free text (not starting with "{") and invalid JSON
# are ignored. The engine limits the description to 255 characters, the
# comment has no limit.
META_JSON_FIELDS = ('description', 'comment')
# Keys reserved as in AWS (aws:* tags are set by the platform only): left
# out of the JSON fields.
META_RESERVED_PREFIX = 'aws:'
# vendor_data: [VENDORDATA] static-dir files, merged in this order.
VENDOR_DATA_DEFAULT = 'default.json'
VENDOR_DATA_DATACENTER = 'datacenter-%s.json'
VENDOR_DATA_CLUSTER = 'cluster-%s.json'
VENDOR_DATA_STATIC_KEY = 'static'
# The key cloud-init applies (sources.convert_vendordata); in
# vendor_data2.json: the cloud-init parts of the target answers.
VENDOR_DATA_CLOUD_INIT_KEY = 'cloud-init'
VENDOR_DATA_RESERVED_NAMES = (
    VENDOR_DATA_STATIC_KEY,
    VENDOR_DATA_CLOUD_INIT_KEY,
)
# A vendor_data file or a dynamic target answer larger than this is
# refused.
VENDOR_DATA_MAX_BYTES = 1024 * 1024
# Drop-in cloud-init parts of packages and of the administrator; content
# goes as is and must start like a cloud-init user-data part.
VENDOR_DATA_PART_SUFFIXES = ('.yaml', '.yml', '.cfg', '.sh', '.part')
VENDOR_DATA_PART_HEADERS = ('#', 'Content-Type:', 'MIME-Version:')
# cloud-init names unnamed parts part-001, part-002... separately for
# vendor_data and vendor_data2 and writes the scripts of both to the same
# scripts/vendor/ directory, so a script of one replaces the script of the
# other. The parts of drop-ins and targets are therefore served as MIME
# documents with a file name, of the subtype cloud-init guesses the type
# of the payload for. cloud-init parses a part as MIME when its first
# bytes hold this mark (any case); such parts are served as they are.
VENDOR_DATA_PART_SUBTYPE = 'x-not-multipart'
VENDOR_DATA_MIME_MARK = 'mime-version:'
VENDOR_DATA_MIME_SCAN = 4096
# Drop-in dynamic targets: <name>.conf with a [TARGET] section.
VENDOR_TARGET_SUFFIX = '.conf'
VENDOR_TARGET_SECTION = 'TARGET'
VENDOR_TARGET_SCHEMES = ('http://', 'https://', 'unix:/')
VENDOR_TARGET_UNIX = 'unix:'
# EC2 meta-data providers: <name>.conf with an [EC2] section; branches of
# meta-data/ in the latest version only.
EC2_PROVIDER_SUFFIX = '.conf'
EC2_PROVIDER_SECTION = 'EC2'
EC2_PROVIDER_SEGMENT = r'[A-Za-z0-9._-]+'
# Depth of a provider value, counted from meta-data/.
EC2_PROVIDER_MAX_DEPTH = 8
# Instance tags of the "aws:" namespace: the provider's value wins.
EC2_PROVIDER_TAG_PREFIX = 'aws:'
DEBUG_IDENTITY_PATH = '/_debug/identity'
CLOUD_CONFIG_HEADER = '#cloud-config\n'
ENI_CONTENT = 'content/0000'
ENI_PATH = '/etc/network/interfaces'
IGNITION_HOSTNAME_PATH = '/etc/hostname'
# Payload ISO layout (the engine's config drive).
ISO_LATEST_DIR = os.path.join('openstack', 'latest')
ISO_CONTENT_DIR = os.path.join('openstack', 'content')
# A config drive holds kilobytes; refuse to copy more.
PAYLOAD_MAX_BYTES = 16 * 1024 * 1024
