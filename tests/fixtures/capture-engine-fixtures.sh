#!/bin/bash
# Capture golden fixtures for the cloud-init/Ignition renderers from a real
# engine: for each scenario a disk-less VM with one vNIC is created with the
# given initialization, started (the first start attaches the payload ISO),
# its REST representation and the ISO content are saved, then the VM is
# stopped and removed. See docs/testing.md.
#
# Environment (required):
#   ENGINE_URL            https://engine.example.com/ovirt-engine
#   ENGINE_PASSWORD_FILE  local file whose first line is the password of
#                         ENGINE_USER (never printed)
#   CLUSTER               cluster of the VMs
#   PROFILE               vNIC profile of a network (any network will do)
#   HOST_SSH              ssh destination (root) of the vdsm host that runs
#                         the VMs; it needs virsh and xorriso
# Optional:
#   ENGINE_USER           default admin@internal
#   ENGINE_CA             CA file of the engine; default: the system CAs
#   HOST                  engine name of that host: the VMs are pinned to
#                         it (needed when the cluster has several hosts)
#
# The fixtures must not carry data of the environment they were taken in:
# normalize() replaces the host address with 192.0.2.10 (RFC 5737) and the
# network name with meta-net. Check the diff before committing.
# The root password of the scenarios is "secret"; nothing else is secret.
#
# usage: tests/fixtures/capture-engine-fixtures.sh [scenario...]
set -euo pipefail

: "${ENGINE_URL:?ENGINE_URL is required}"
: "${ENGINE_PASSWORD_FILE:?ENGINE_PASSWORD_FILE is required}"
: "${CLUSTER:?CLUSTER is required}"
: "${PROFILE:?PROFILE is required}"
: "${HOST_SSH:?HOST_SSH is required}"
ENGINE_USER=${ENGINE_USER:-admin@internal}
ENGINE_CA=${ENGINE_CA:-}
HOST=${HOST:-}
SCRUB_ADDRESS=192.0.2.10
SCRUB_NETWORK=meta-net

here=$(cd "$(dirname "$0")" && pwd)
out=$here/engine
mkdir -p "$out"

KEY1='ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGq0dZ7Kq7x0mKcC1yVb5mP8C0o0WmP5y8Qw2r0l2f1a user1@example'
KEY2='ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQC7fake user2@example'

# host COMMAND: runs COMMAND on the vdsm host (expanded here on purpose).
host() {
    # shellcheck disable=SC2029
    ssh "$HOST_SSH" "$@" 2>/dev/null
}

# curl configuration with the credentials, read from stdin by curl -K, so
# that the password is in no command line.
curl_auth() {
    local pw
    pw=$(head -n 1 "$ENGINE_PASSWORD_FILE")
    pw=${pw//\\/\\\\}
    pw=${pw//\"/\\\"}
    printf 'user = "%s:%s"\n' "$ENGINE_USER" "$pw"
}

# engine_curl PATH ACCEPT [curl args...]
engine_curl() {
    local path=$1 accept=$2
    shift 2
    curl_auth | curl -s ${ENGINE_CA:+--cacert "$ENGINE_CA"} -K - \
        -H "Accept: application/$accept" "$@" "$ENGINE_URL/api/$path"
}

# api METHOD PATH [BODY]: JSON request, prints the JSON response.
api() {
    local method=$1 path=$2 body=${3:-}
    if [ -n "$body" ]; then
        engine_curl "$path" json -X "$method" \
            -H 'Content-Type: application/json' --data-binary "$body"
    else
        engine_curl "$path" json -X "$method"
    fi
}

# api_get PATH [TYPE]: GET with All-Content, TYPE json (default) or xml.
# The agent reads the API through ovirtsdk4, which parses XML: vm.xml is
# what its golden tests load; vm.json is kept for reading.
api_get() {
    engine_curl "$1" "${2:-json}" -H 'All-Content: true'
}

jq_py() {
    python3 -c "import json,sys; d=json.load(sys.stdin); print($1)"
}

profile_id() {
    api GET vnicprofiles | jq_py "[p['id'] for p in d['vnic_profile'] if p['name']=='$PROFILE'][0]"
}

# scenario_body NAME -> JSON body of POST /vms
scenario_body() {
    python3 - "$1" "$CLUSTER" "$HOST" "$KEY1" "$KEY2" <<'EOF'
import json
import sys

name, cluster, host, key1, key2 = sys.argv[1:6]
init = {}
os_type = 'other_linux'
if name == 'basic':
    init = {'host_name': 'basic.example.com', 'authorized_ssh_keys': key1}
elif name == 'full':
    init = {
        'host_name': 'full-vm',
        'authorized_ssh_keys': key1 + '\n\n' + key2 + '\n',
        'user_name': 'clouduser',
        'timezone': 'Europe/Moscow',
        'root_password': 'secret',
        'regenerate_ssh_keys': 'true',
        'custom_script': 'write_files:\n  - path: /tmp/custom\n'
        '    content: "custom script ran"\nruncmd:\n  - touch /tmp/custom-runcmd\n',
    }
elif name in ('static-openstack', 'static-eni'):
    init = {
        'host_name': name,
        'authorized_ssh_keys': key1,
        'dns_servers': '10.99.0.1 1.1.1.1',
        'dns_search': 'example.com lab.example.com',
        'cloud_init_network_protocol': (
            'openstack_metadata' if name == 'static-openstack' else 'eni'
        ),
        'nic_configurations': {
            'nic_configuration': [
                {
                    'name': 'eth0',
                    'on_boot': 'true',
                    'boot_protocol': 'static',
                    'ip': {
                        'address': '10.99.0.50',
                        'netmask': '255.255.255.0',
                        'gateway': '10.99.0.1',
                    },
                },
                {'name': 'eth1', 'on_boot': 'true', 'boot_protocol': 'dhcp'},
            ]
        },
    }
elif name == 'ignition':
    os_type = 'rhcos_x64'
    init = {
        'host_name': 'ign-vm',
        'authorized_ssh_keys': key1,
        'user_name': 'core2',
        'root_password': 'secret',
        'custom_script': json.dumps(
            {
                'ignition': {'version': '3.1.0'},
                'passwd': {'users': [{'name': 'core', 'sshAuthorizedKeys': [key2]}]},
                'storage': {
                    'files': [
                        {
                            'path': '/etc/motd',
                            'mode': 420,
                            'contents': {'source': 'data:,hello'},
                        }
                    ]
                },
            }
        ),
    }
elif name == 'runonce':
    init = {'host_name': 'before-runonce', 'authorized_ssh_keys': key1}
else:
    sys.exit('unknown scenario ' + name)
body = {
    'name': 'fx-' + name,
    'cluster': {'name': cluster},
    'template': {'name': 'Blank'},
    'memory': 128 * 1048576,
    'memory_policy': {'guaranteed': 128 * 1048576, 'max': 256 * 1048576},
    'os': {'type': os_type, 'boot': {'devices': {'device': ['network']}}},
    'type': 'server',
    'initialization': init,
}
if host:
    body['placement_policy'] = {
        'affinity': 'pinned',
        'hosts': {'host': [{'name': host}]},
    }
print(json.dumps(body))
EOF
}

RUNONCE_INIT='{"vm":{"initialization":{"host_name":"after-runonce","user_name":"runonce-user","root_password":"secret","authorized_ssh_keys":"'"$KEY2"'","custom_script":"runcmd:\n  - touch /tmp/runonce\n"}},"use_cloud_init":"true"}'

wait_status() {
    local vm=$1 want=$2 s=
    for _ in $(seq 120); do
        s=$(api GET "vms/$vm" | jq_py "d.get('status')")
        case " $want " in *" $s "*) return 0 ;; esac
        sleep 2
    done
    echo "timeout waiting for $vm to be $want (is $s)" >&2
    return 1
}

capture_iso() {
    local vm=$1 dest=$2
    rm -rf "$dest"
    mkdir -p "$dest"
    host "set -e
        for i in \$(seq 30); do
            iso=\$(virsh -r dumpxml $vm 2>/dev/null | grep -o '/run/vdsm/payload/[^\"'\'']*' | head -1)
            [ -n \"\$iso\" ] && break; sleep 1
        done
        test -n \"\$iso\"
        d=\$(mktemp -d)
        xorriso -osirrox on -indev \"\$iso\" -extract / \"\$d\" >/dev/null 2>&1
        cp \"\$iso\" \"\$d/.payload.img\"
        tar czf - -C \"\$d\" . ; rm -rf \"\$d\"" | tar xzf - -C "$dest"
    # The image itself, for the reader of the agent (pycdlib).
    gzip -9 -n -c "$dest/.payload.img" > "$dest/../payload.img.gz"
    rm -f "$dest/.payload.img"
    host "virsh -r dumpxml $vm" > "$dest/../domain.xml" || true
}

run_scenario() {
    local name=$1 dir=$out/$1 old vm
    echo "== $name"
    mkdir -p "$dir"
    old=$(api GET "vms?search=name=fx-$name" | jq_py "(d.get('vm') or [{}])[0].get('id','')")
    if [ -n "$old" ]; then
        api POST "vms/$old/stop" '{}' >/dev/null || true
        wait_status "$old" down || true
        api DELETE "vms/$old" >/dev/null
        sleep 3
    fi
    vm=$(api POST vms "$(scenario_body "$name")" | jq_py "d.get('id') or d")
    api POST "vms/$vm/nics" '{"name":"nic1","interface":"virtio","vnic_profile":{"id":"'"$(profile_id)"'"}}' >/dev/null
    if [ "$name" = runonce ]; then
        api POST "vms/$vm/start" '{}' | jq_py "d.get('status')"
        wait_status "$vm" "up powering_up"
        sleep 5
        api POST "vms/$vm/stop" '{}' >/dev/null
        wait_status "$vm" down
        api POST "vms/$vm/start" "$RUNONCE_INIT" | jq_py "d.get('status'), (d.get('fault') or {}).get('detail')"
    else
        api POST "vms/$vm/start" '{}' | jq_py "d.get('status'), (d.get('fault') or {}).get('detail')"
    fi
    wait_status "$vm" "up powering_up"
    capture_iso "$vm" "$dir/iso"
    api_get "vms/$vm" | python3 -m json.tool > "$dir/vm.json"
    api_get "vms/$vm" xml > "$dir/vm.xml"
    api_get "vms/$vm/nics" | python3 -m json.tool > "$dir/nics.json"
    api POST "vms/$vm/stop" '{}' >/dev/null
    wait_status "$vm" down
    api DELETE "vms/$vm" >/dev/null
    normalize "$dir"
    echo "$name: $(find "$dir/iso" -type f | sed "s|$dir/iso/||" | tr '\n' ' ')"
}

# Drop the bulky OVF snapshot of the VM, which the agent never reads, and
# replace the data of the environment: the address of the host (the VM's
# display address, the subject of the display certificate, the VNC listen
# address), the engine's CA certificate (its subject names the engine) and
# the name of the network.
normalize() {
    rm -f "$1/vm-before-start.json"
    python3 - "$1" "$SCRUB_ADDRESS" "$SCRUB_NETWORK" <<'EOF'
import json
import os
import re
import sys

PEM = re.compile(
    r'-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----', re.DOTALL
)
PEM_PLACEHOLDER = '-----BEGIN CERTIFICATE-----\nREMOVED\n-----END CERTIFICATE-----'

base, scrub_address, scrub_network = sys.argv[1:4]
vm_json = os.path.join(base, 'vm.json')
with open(vm_json) as f:
    vm = json.load(f)
vm.get('initialization', {}).pop('configuration', None)
address = (vm.get('display') or {}).get('address') or (
    vm.get('host') or {}
).get('address')
display = vm.get('display') or {}
if 'content' in (display.get('certificate') or {}):
    display['certificate']['content'] = PEM_PLACEHOLDER + '\n'
with open(vm_json, 'w') as f:
    json.dump(vm, f, indent=4, sort_keys=True)
    f.write('\n')

for name in ('vm.json', 'vm.xml', 'nics.json', 'domain.xml'):
    path = os.path.join(base, name)
    if not os.path.exists(path):
        continue
    with open(path) as f:
        text = f.read()
    if name == 'vm.xml':
        text = re.sub(
            r'\s*<configuration>.*?</configuration>', '', text, flags=re.DOTALL
        )
        text = PEM.sub(PEM_PLACEHOLDER, text)
    if address:
        text = text.replace(address, scrub_address)
    text = re.sub(
        r'(<ovirt-vm:network>)[^<]*(</ovirt-vm:network>)',
        r'\g<1>%s\g<2>' % scrub_network,
        text,
    )
    with open(path, 'w') as f:
        f.write(text)
EOF
}

if [ "$#" -eq 0 ]; then
    set -- basic full static-openstack static-eni ignition runonce
fi
for s in "$@"; do
    run_scenario "$s"
done
