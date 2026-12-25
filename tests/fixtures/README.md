# Fixtures

## `engine/`: reference data from a real engine

Captured by `capture-engine-fixtures.sh` from an oVirt 4.5 engine and one of its vdsm hosts
(see [docs/testing.md](../../docs/testing.md)). For each scenario the script:

1. creates a VM `fx-<scenario>` without disks with the given initialization;
2. starts it: on the first start the engine attaches the payload ISO;
3. saves the files;
4. stops and removes the VM.

| File | What it is | Read by |
|---|---|---|
| `vm.xml` | the VM from the REST API (`All-Content: true`), XML as parsed by `ovirtsdk4` | `tests/unit/engine_fixtures.py` → `datasource.rest.vm_data` |
| `vm.json` | the same in JSON, for humans | — |
| `nics.json` | the VM's vNICs | — |
| `payload.img.gz` | the payload ISO built by vdsm (`mkisofs -R -J`) | `PayloadStore` tests (pycdlib), the functional test |
| `iso/openstack/...` | the files of this ISO (extracted with `xorriso` on the host) | rendering golden tests |
| `domain.xml` | the domain XML of the running VM (`virsh dumpxml`) | — |

The script normalizes what it saves: `initialization.configuration` (the VM's OVF snapshot,
not needed by the agent) is removed from `vm.json` and `vm.xml`, and the data of the
environment is replaced with placeholders: the host address with `192.0.2.10` (RFC 5737), the
engine CA certificate with `REMOVED`, the network name with `meta-net`. Look through the diff
for anything else of your environment before committing new fixtures.

| Scenario | Initialization |
|---|---|
| `basic` | hostname and one SSH key |
| `full` | two keys, a user, timezone, root password, `regenerate_ssh_keys`, a custom script with `write_files` and `runcmd` |
| `static-openstack` | static IPv4 and DHCP, DNS; protocol `openstack_metadata` → `network_data.json` |
| `static-eni` | the same with protocol `eni` → `content/0000` and `network_config` |
| `ignition` | OS `rhcos_x64`, the custom script is an Ignition 3.1.0 configuration, root password |
| `runonce` | a normal first start, stop, then Run Once with another hostname, user and custom script |

The fixtures hold no secrets: the scenarios' root password is `secret`, the SSH keys are not
real. The REST API does not return the password; it is only in the ISO's `user_data`.

Capture again (all scenarios or selected ones):

```bash
export ENGINE_URL=https://engine.example.com/ovirt-engine
export ENGINE_PASSWORD_FILE=~/.ovirt-admin-password   # first line: password of admin@internal
export ENGINE_CA=~/engine-ca.pem                      # optional
export CLUSTER=Default PROFILE=meta-net HOST_SSH=root@host1.example.com
export HOST=host1                                     # pin the VMs to this host (optional)
tests/fixtures/capture-engine-fixtures.sh
tests/fixtures/capture-engine-fixtures.sh full ignition
```

The script passes the password to curl on stdin and never prints it. The host needs `virsh`
and `xorriso` (to extract the `iso/` directory; the agent itself does not use xorriso).

## `hook/`: input domain XML of the vdsm hook

`x86-payload.xml` is the domain XML that vdsm passes to `before_vm_start` for the VM `fx-basic`:
x86_64, smbios sysinfo, the payload drive `/run/vdsm/payload/<vm>.img`, an empty CD-ROM and one
vNIC. The tests derive the other variants (no payload, not x86, no sysinfo) by editing this
file.
