# ovirt-ovn-metadata-agent

A metadata service for oVirt VMs in OVN networks, modelled on neutron-ovn-metadata-agent:
a VM gets its cloud-init data from `http://169.254.169.254` (OpenStack and EC2 formats)
instead of a config drive ISO. The agent runs on every oVirt host; `ovirt-engine` is not
modified.

All options are in [etc/ovirt-ovn-metadata-agent.conf](etc/ovirt-ovn-metadata-agent.conf)
with their defaults. Options are read when the agent starts; after a configuration change run
`systemctl restart ovirt-ovn-metadata-agent` (the haproxy processes keep running).

## How it works

- **Networks.** `ovirt-provider-ovn` creates a metadata port in every OVN network with
  metadata enabled. For each such network that has VMs on this host, the agent creates a
  network namespace `ovnmeta-<network id>` connected to `br-int` with the metadata port's
  addresses and `169.254.169.254`, and starts haproxy in it. haproxy forwards requests to the
  agent's unix socket and adds the network id, the client IP and a per-network key.
- **Identity.** The agent maps the client IP to the VM port through the namespace's neighbour
  table and the OVN Southbound `Port_Binding`, and the port's MAC to the VM through the engine
  REST API (the VM's MAC is unique in its data center).
- **Data.** The VM's data comes from the engine REST API (read-only service account). What the
  REST API does not expose (the root password, Run Once parameters) comes from the VM's
  payload ISO, which the vdsm hook hands over to the agent.
- **The service proxy** (off by default) passes TCP connections from the VMs of a network to
  addresses of the management network that the host's administrator chose:
  [Service proxy](#service-proxy).
- **The vdsm hook** (`before_vm_start`) asks the agent whether the VM has a NIC in a network
  with the metadata service. If so, it marks the VM as `OpenStack Compute` in its SMBIOS data,
  so that cloud-init picks the OpenStack datasource, and removes the payload ISO from the VM
  after the agent copied it. Any failure leaves the VM unchanged: it then starts the old way,
  with the ISO. The VM custom property `ovn_metadata` (`auto` by default, `on`, `off`) turns
  this off for a single VM; to use it, define it in the engine with `engine-config -s
  UserDefinedVMProperties=...`.

## Installation

### Requirements

- An oVirt 4.5 host on el8, el9 or el10 with vdsm and the OVN driver of the provider
  (`ovirt-provider-ovn-driver`, the host is connected to OVN central).
- `ovirt-provider-ovn` 1.3.0 or newer: it creates the metadata port of OVN networks with
  metadata enabled (`ovn_metadata_enabled`).
- The repositories of the dependencies (`python3-ovsdbapp`, `python3-pyroute2`,
  `python3-pycdlib`, `python3-ovirt-engine-sdk4`, `haproxy`, `vdsm`,
  `ovirt-openvswitch-ovn-host`) are those of an oVirt host:
  - el9: `centos-release-ovirt45`;
  - el10: the `ovirt/ovirt-master-snapshot` COPR and `ovirt-release-master`, EPEL, CRB;
  - el8: `centos-release-ovirt45`; the CentOS 8 Stream mirrors are closed, its repositories
    are on `vault.centos.org`. Rocky Linux 8 ships `centos-release-ovirt45`, AlmaLinux 8 does
    not; CI tests el8 on Rocky Linux 8.

  [automation/el-repos.sh](automation/el-repos.sh) enables them the way CI does.

### Package

RPMs for el8, el9 and el10 are attached to the
[GitHub releases](https://github.com/Ride7Thus/ovirt-ovn-metadata-agent/releases):

```bash
dnf install https://github.com/Ride7Thus/ovirt-ovn-metadata-agent/releases/download/v0.3.0/ovirt-ovn-metadata-agent-0.3.0-1.el9.noarch.rpm
```

| Path | What |
|---|---|
| `/usr/bin/ovirt-ovn-metadata-agent` | the agent: `run`, `status`, `cleanup` |
| `/usr/libexec/vdsm/hooks/before_vm_start/50_ovirt_ovn_metadata` | the vdsm hook |
| `/etc/ovirt-ovn-metadata-agent/ovirt-ovn-metadata-agent.conf` | main configuration (`0640 root:ovirt-ovn-metadata`); better left unchanged |
| `/etc/ovirt-ovn-metadata-agent/conf.d/` | host settings (`0750`), read after the main file in name order |
| `/etc/ovirt-ovn-metadata-agent/{vendor-data.d,vendor-targets.d,ec2-meta.d}/` | drop-ins of the administrator |
| `/usr/lib/ovirt-ovn-metadata-agent/{vendor-data.d,vendor-targets.d,ec2-meta.d}/` | drop-ins of packages of host services |
| `/run/ovirt-ovn-metadata-agent/` | state: haproxy configurations, the agent's sockets, payload copies |
| `ovirt-ovn-metadata-agent.service` | systemd unit (disabled after installation) |

The package creates the user and group `ovirt-ovn-metadata` (haproxy runs as them) and adds
the `vdsm` user to the group: the hook reaches the agent's `control.sock` in the state
directory.

### Engine service account

The agent reads VM data through the REST API as a dedicated user with the system role
`ReadOnlyAdmin` (it is enough, `initialization` included). On the engine:

```bash
ovirt-aaa-jdbc-tool user add ovirt-ovn-metadata --attribute=firstName=ovn --attribute=lastName=metadata
ovirt-aaa-jdbc-tool user password-reset ovirt-ovn-metadata --password-valid-to="2030-01-01 00:00:00Z"
```

Then in the Administration Portal: Administration → Users → Add → `ovirt-ovn-metadata`
(`internal-authz`); Administration → Configure → System Permissions → Add →
`ovirt-ovn-metadata`, role `ReadOnlyAdmin`.

### Host configuration

```bash
cat > /etc/ovirt-ovn-metadata-agent/conf.d/10-engine.conf <<'EOF'
[ENGINE]
url=https://engine.example.com/ovirt-engine
EOF
# the password of the account is the only line of the file; typing it keeps it out of the
# shell history
( umask 077; read -rs PW && printf '%s\n' "$PW" > /etc/ovirt-ovn-metadata-agent/engine.secret )
systemctl enable --now ovirt-ovn-metadata-agent
```

Defaults: the user `ovirt-ovn-metadata@internal`, the engine CA
`/etc/pki/vdsm/certs/cacert.pem` (present on every host), the OVN Southbound address and
certificates from the OVS settings made by the provider's driver. `vdsm` gets its new group
on the next start of `vdsmd`: put the host into maintenance and restart `vdsmd` (or reboot the
host). Until then the hook cannot reach the agent and VMs start the old way, with the ISO.

### Check

```bash
ovirt-ovn-metadata-agent status          # networks, namespaces, haproxy
journalctl -u ovirt-ovn-metadata-agent
```

In a VM started on this host in an OVN network with metadata:
`curl http://169.254.169.254/openstack/latest/meta_data.json`; `cloud-id` says `openstack`.

### Upgrade

`dnf upgrade`, or `dnf install` the RPM of a new release. The package restarts the agent if it
was running; haproxy and the network namespaces are not restarted, so connections through the
service proxy stay open. While the agent restarts
(a few seconds) haproxy may answer a VM with 503; cloud-init then retries. Your files in
`/etc` are kept; if you changed the main configuration and the package brings a different one,
the new one is saved next to it as `.rpmnew`.

### Removal

`dnf remove ovirt-ovn-metadata-agent` stops the agent and removes everything it created on the
host: haproxy, the `ovnmeta-*` and `ovnsvc-*` network namespaces, the `ovm*` and `ovp*` OVS
ports, the state directory.
The administrator's files in `/etc/ovirt-ovn-metadata-agent` (`conf.d/`, `engine.secret`,
drop-ins) and the user and group `ovirt-ovn-metadata` stay.

### Limitations

- IPv4 only (`169.254.169.254`).
- The hook changes x86 VMs only (the OpenStack mark is set in SMBIOS). VMs of other
  architectures start the old way, with the ISO; they can use the metadata service if their
  image sets a `datasource_list` with OpenStack or Ec2.
- VMs initialized from the ISO before the agent was installed do not look for the metadata
  service: the engine wrote `datasource_list: ["NoCloud", "ConfigDrive"]` into their
  `/etc/cloud/cloud.cfg`. Remove the line in the guest by hand or with configuration
  management.
- The root password and Run Once parameters come from the payload ISO, so they exist only for
  the first start and for Run Once. The root password is served for
  `root-password-window` seconds after the start (`[METADATA] root-password-exposure`).
- SELinux enforcing mode is verified on el8 (the agent and haproxy run as
  `unconfined_service_t`, the hook in the vdsm domain, no denials) and, for the agent and
  haproxy, on el9; on el10 the package is only built and installed in CI.

### Troubleshooting

| Symptom | Where to look |
|---|---|
| The agent does not start | `journalctl -u ovirt-ovn-metadata-agent`: configuration errors (exit code 2), no connection to the OVN Southbound or the engine |
| A network is not served | `ovirt-ovn-metadata-agent status`; with `provision-mode=local-vms` a network is served only while this host has a VM of it |
| A VM gets 403 or 404 | the agent's journal (lines `network=... ip=... mac=...`); the VM must be found by its MAC in the host's data center |
| A VM used ConfigDrive | the vdsm log (`50_ovirt_ovn_metadata: rc=...`); `id vdsm`: is it in the group `ovirt-ovn-metadata`, was `vdsmd` restarted since |
| haproxy log | `journalctl -t haproxy-ovn-metadata-<network id>`, for the service proxy `journalctl -t haproxy-ovn-service-<network id>` |
| VMs can not connect through the service proxy | `ovirt-ovn-metadata-agent status`: is the target `reachable` from this host, is the network listed and its haproxy alive |
| Namespaces and haproxy left after a crash | `systemctl stop ovirt-ovn-metadata-agent; ovirt-ovn-metadata-agent cleanup` |

Releases and versioning: [Maintainers.md](Maintainers.md).

## vendor_data: a common cloud-config for VMs

Files in `/etc/ovirt-ovn-metadata-agent/vendor-data.d/` (`[VENDORDATA] static-dir`):
`default.json` for all VMs, `datacenter-<data center name>.json` and
`cluster-<cluster name>.json` on top of it. Dictionaries are merged recursively, other values
are replaced; the cluster wins over the data center. The files are re-read when they change,
no restart is needed.

cloud-init applies the `cloud-init` key of vendor data (a cloud-config string); the VM's user
can turn it off with `vendor_data: {enabled: false}`.

`default.json` (see [etc/vendor-data.d/default.json.example](etc/vendor-data.d/default.json.example)):

```json
{
  "cloud-init": "#cloud-config\npackages:\n  - qemu-guest-agent\nruncmd:\n  - [systemctl, enable, --now, qemu-guest-agent]\n"
}
```

`cluster-Production.json`, another NTP server for the cluster `Production`:

```json
{
  "cloud-init": "#cloud-config\nntp:\n  servers: [ntp1.prod.example.com]\npackages:\n  - qemu-guest-agent\n"
}
```

Check in a VM:

```sh
curl -s http://169.254.169.254/openstack/latest/vendor_data.json
cloud-init query vendordata
```

### A script or cloud-config of a host service

A service's package drops its part into `/usr/lib/ovirt-ovn-metadata-agent/vendor-data.d/`
without touching the agent's configuration. The suffixes are `.yaml`, `.yml`, `.cfg`
(cloud-config), `.sh` (script) and `.part` (any cloud-init format). The first line must be
`#cloud-config`, `#!…` or another cloud-init header. Mode `0644 root`: a file writable by its
group or by others is skipped.

```sh
# /usr/lib/ovirt-ovn-metadata-agent/vendor-data.d/50-backup-agent.sh
#!/bin/sh
curl -fsS https://backup.example.com/install.sh | sh
```

The agent collects all parts in name order into `"cloud-init": [part, …]` and puts the
`cloud-init` of the administrator's JSON files last. Each part is served as a MIME document
named after its file (`50-backup-agent.sh`): cloud-init writes the scripts of `vendor_data` and
`vendor_data2` into the same directory `scripts/vendor/` and names unnamed parts of both
`part-001`, …, so one file's script would overwrite another's. A part that already is a MIME
document (has `MIME-Version:`) is served as is; give it a name in `Content-Disposition`.
The administrator controls the parts through `/etc/ovirt-ovn-metadata-agent/vendor-data.d/`:
- a file of the same name replaces the package's part;
- `ln -s /dev/null /etc/ovirt-ovn-metadata-agent/vendor-data.d/50-backup-agent.sh` turns it off.

The directories are re-read on every request, no restart of the agent is needed.

If the data depends on the VM, the service answers the agent on its own unix socket and
registers with a file `/usr/lib/ovirt-ovn-metadata-agent/vendor-targets.d/<name>.conf`:

```ini
[TARGET]
url=unix:/run/backup-agent/vendordata.sock
# optional: timeout (default: dynamic-timeout), ca-file (for https)
timeout=3
```

The agent sends `POST /` with the VM's JSON (below) to the socket and puts the answer into
`vendor_data2.json` under the target's name. The agent also adds the `cloud-init` key of the
answer (a string or a list of parts) to the top-level `cloud-init` of `vendor_data2.json`, and
cloud-init runs it (check in the VM: `cloud-init query vendordata2`). There the parts are named
`<target>-1`, `<target>-2`, … (the script of the target `backup-agent` is
`/var/lib/cloud/instance/scripts/vendor/backup-agent-1` in the VM). A target file is turned off
or replaced like a part, through `/etc/ovirt-ovn-metadata-agent/vendor-targets.d/`. The names
`static` and `cloud-init` are reserved.

### Dynamic vendor_data2.json

External services, like `DynamicJSON` in Nova (`name@unix:/socket` works here too):

```ini
[VENDORDATA]
dynamic-targets=inventory@https://cmdb.example.com/vendordata
dynamic-timeout=5
dynamic-ca-file=/etc/pki/tls/certs/cmdb-ca.pem
```

The agent sends a POST with the JSON `{"vm-id" (the oVirt VM id), "instance-id", "hostname",
"project-id" (the data center id), "image-id" (the template id), "metadata" (the VM's meta)}`
and expects a JSON object. Match VMs by `vm-id`: with `instance-id-mode=per-boot` the
`instance-id` changes on every boot. The answer is cached for `[ENGINE] cache-ttl`. The VM gets
`{"static": <vendor_data.json>, "inventory": <answer>}`. A target that does not answer in time
or returns something other than JSON is skipped with a warning in the agent's journal.

## EC2 meta-data branches of host services

On AWS a VM learns about the decisions of services from IMDS: Auto Scaling, spot, scheduled
events. Scripts and AWS SDKs poll these paths every few seconds. A host service serves such
branches through the agent with one file
`/usr/lib/ovirt-ovn-metadata-agent/ec2-meta.d/<name>.conf` (sample:
[etc/ec2-meta.d/example.conf.example](etc/ec2-meta.d/example.conf.example)):

```ini
# /usr/lib/ovirt-ovn-metadata-agent/ec2-meta.d/autoscaling.conf
[EC2]
url=unix:/run/ovirt-ovn-metadata-agent-autoscaling/ec2.sock
paths=autoscaling,spot,events/recommendations
tags=true
cache-ttl=5
timeout=2
```

The agent sends the service the same POST as to vendor_data targets (the VM is `vm-id`). The
service answers `404` if the VM is not its own, or with the VM's tree:

```json
{"autoscaling": {"target-lifecycle-state": "Terminated"},
 "spot": {"instance-action": "{\"action\": \"terminate\", \"time\": \"2026-12-25T10:00:00Z\"}",
          "termination-time": "2026-12-25T10:00:00Z"},
 "tags": {"aws:autoscaling:groupName": "web"}}
```

Objects become directories, strings become leaves served as they are. Send JSON values such as
`spot/instance-action` as strings. In the VM:

```sh
curl -s http://169.254.169.254/latest/meta-data/autoscaling/target-lifecycle-state
curl -s http://169.254.169.254/latest/meta-data/tags/instance/aws:autoscaling:groupName
```

Rules:
- **Paths.** The branches exist in the `latest` version only: cloud-init in Ec2 mode uses
  `2009-04-04` and does not poll the service. Built-in keys (`instance-id`, `placement`,
  `tags`, …) cannot be taken. Keys outside `paths`, numbers, `true`/`false`, lists and `null`
  are dropped with an error in the journal.
- **Overlapping paths.** If the paths of two providers overlap (`spot` and
  `spot/termination-time`), the provider whose file name sorts first wins and the other is
  skipped with an error. So a file with an earlier name installed later displaces a provider
  that already works. Sibling paths (`events/recommendations` and `events/maintenance`) do not
  interfere.
- **Tags** of `tags=true` appear in `tags/instance/` only with
  `[METADATA] ec2-instance-tags=true`. For `aws:*` keys the provider wins, for others the VM's
  custom properties and tags.
- **Cache.** An answer is kept for `cache-ttl` seconds (5), a `404` for `negative-cache-ttl`
  (60). If the service is unavailable, the last answer not older than `stale-ttl` (600) is
  served. The service is asked only for the `meta-data/` listing, its own paths and `tags/`,
  one request per VM at a time.
- **`timeout`**: keep it small, the `meta-data/` listing waits for the providers one by one.
- **IMDSv2:** the token is checked before the service is asked.
- **Rate limit.** With `[HAPROXY] rate-limit=true`, polling every 5 s together with the SDK's
  requests soon hits `429`: raise `base-query-rate-limit` and `burst-query-rate-limit`.
- **CA.** For `https` the default CA is `[VENDORDATA] dynamic-ca-file`; set another with the
  `ca-file` option of the file.
- **The administrator** replaces a package's file with a file of the same name in
  `/etc/ovirt-ovn-metadata-agent/ec2-meta.d/` or turns it off with a link to `/dev/null`. No
  restart of the agent is needed.

## meta from custom properties and VM tags

```ini
[METADATA]
meta-sources=custom-properties, tags
ec2-instance-tags=true
```

A VM with the custom property `sap_agent=true` and the tags `web`, `prod` gets in
`meta_data.json`:

```json
"meta": {"sap_agent": "true", "ovirt-tags": "prod,web", ...}
```

and in EC2 `/latest/meta-data/tags/instance/sap_agent`. Keys that the engine passes in the
cloud-init settings are not overwritten.

### Tags from the VM description or comment

Key–value pairs can be set in the VM's **Description** or **Comment** field as a JSON object of
strings:

```ini
[METADATA]
meta-sources=tags, comment
ec2-instance-tags=true
```

The VM comment `{"team": "web", "env": "prod"}` gives `"meta": {"team": "web", "env": "prod",
"ovirt-tags": ...}` and `/latest/meta-data/tags/instance/team`.

- Sources apply in the order of `meta-sources`; for equal keys the last one wins.
- Text that does not start with `{` (an ordinary description) is ignored silently. Invalid JSON
  or another parsing error: the field is ignored, with one warning per VM and field text in the
  journal. The rest of the VM's data is served as usual.
- Keys with a non-string value, empty keys and `aws:*` keys are dropped, as on AWS: the `aws:`
  prefix is reserved for the platform.
- The engine limits **Description** to 255 characters (ASCII and letters); **Comment** has no
  limit. Use the comment for a long set of tags.
- Anyone who can edit the VM can change these fields. Do not use these tags for decisions that
  only the platform should make.

## A custom user_data template

```ini
[METADATA]
user-data-template=/etc/ovirt-ovn-metadata-agent/user-data.j2
```

Start from [etc/user-data.j2.example](etc/user-data.j2.example): it renders exactly what the
agent serves without a template. Example: a package for all VMs and package upgrades in the
cluster `Production`:

```jinja
{%- set config = dict(cloud_config, packages=['qemu-guest-agent']) -%}
{%- if vm.cluster_name == 'Production' -%}
{%- set config = dict(config, package_upgrade=true) -%}
{%- endif -%}
#cloud-config
{{ config | to_yaml }}{{ custom_script }}
```

The VM's custom script is appended after the YAML part as text. If it has the same key (for
example `packages`), the last one applies, as without a template.

The template runs in the Jinja2 sandbox; an unknown name is an error: the VM gets `500` for
`user_data`, the journal shows the template's path and the reason; the other documents are
served. The template is re-read when it changes. It does not apply to VMs with Ignition or to
data from the ISO (Run Once, engine unreachable).

## IMDSv2

```ini
[METADATA]
imdsv2=optional
```

```sh
TOKEN=$(curl -s -X PUT http://169.254.169.254/latest/api/token \
    -H 'X-aws-ec2-metadata-token-ttl-seconds: 300')
curl -s -H "X-aws-ec2-metadata-token: $TOKEN" \
    http://169.254.169.254/latest/meta-data/instance-id
```

`optional` checks a token only if one is sent; `required` demands it on all EC2 paths.
cloud-init requests tokens only on AWS and Alibaba, so its Ec2 datasource does not work with
`required`: `required` is for VMs where AWS SDKs or the CLI read EC2 metadata. The OpenStack
paths do not need a token. Tokens are valid until the agent restarts.

## Service proxy

VMs of an OVN network often have no way to the management network, and should not have one. The
service proxy gives them a single TCP service there, such as the API of oVirt Kubernetes
Service, whatever their security groups and routers allow:

```
VM -> service proxy IP:port in the VM's network -> haproxy on the VM's host -> target
```

It needs a version of `ovirt-provider-ovn` with the network flag `ovn_service_proxy_enabled`:
the provider then creates the port `ovnsvc-<network id>` with the address and the TCP port
(`ovn_service_proxy_ip`, `ovn_service_proxy_port` of the network). The network needs no metadata
for that; each of the two works with or without the other.

Set the target on every host that may run such VMs and restart the agent:

```ini
# /etc/ovirt-ovn-metadata-agent/conf.d/20-service-proxy.conf
[SERVICE_PROXY]
target=192.0.2.10:9443
```

For each network with the port that has VMs on this host, the agent creates a namespace
`ovnsvc-<network id>` with the port's address and starts a haproxy that passes the connections on
unchanged (TLS is between the VM and the target).

Several TLS services can share the address. `sni-targets` sends the connections that name a service
in their ClientHello (SNI) to that service:

```ini
[SERVICE_PROXY]
target=192.0.2.10:9443
sni-targets=service.example.internal@192.0.2.10:9445
```

Items are separated by commas; names are compared as a whole, without regard to case. All other
connections, TLS or not, go to `target`, and are closed if it is not set: each of the two options
works without the other. The name selects a service and protects nothing: any VM of the network can
send it. With `sni-targets` a client that waits for the server to speak first is passed on to
`target` after 5 seconds.

- **The targets come from the host's configuration only**, never from OVN, and are IP addresses:
  haproxy would resolve a name once, at its start. VMs reach those addresses and ports and nothing
  else of the management network. Every VM of the network can connect, so a target must
  authenticate its clients. It sees the host's address as the client's.
- **Long connections.** There is no idle timeout short of 24 days; dead peers are found by TCP
  keepalive in about a minute. On el8 (haproxy 1.8) that is so towards the VMs only; a target that
  vanished without closing its connections is noticed after `net.ipv4.tcp_keepalive_time` of the
  host (two hours by default), so clients should have a heartbeat of their own.
- **What breaks connections:** the migration of the VM to another host, a new TCP port of the
  network, a change of `[SERVICE_PROXY]` followed by a restart of the agent, a restart of the host.
  Restarts and upgrades of the agent do not. Clients have to reconnect.
- **Limits** keep one VM from taking the whole proxy: `max-connections-per-source` (64) per client
  address, `max-connections` (1024) per network.

`ovirt-ovn-metadata-agent status` shows every target, whether this host can connect to it now, and
the networks:

```
service proxy: target 192.0.2.10:9443 reachable
service proxy: SNI service.example.internal 192.0.2.10:9445 reachable
NETWORK                               NETNS  HAPROXY   ALIVE  NOTE
6f1b3c2a-9d4e-4f5a-8b7c-1234567890ab  yes    12345     yes    port 9443 to 192.0.2.10:9443, service.example.internal@192.0.2.10:9445
```

## Development

```bash
tox                                       # flake8, pylint, black, unit tests
OVN_NEIGH_WAIT=3 tests/functional/run.sh  # OVN, OVS and haproxy in a privileged container
make rpm                                  # on an EL host or container
automation/build-rpm.sh install           # build, rpmlint, install with dependencies (EL, root)
```

What each test level needs, and how to test end to end on an oVirt setup:
[docs/testing.md](docs/testing.md). Releases: [Maintainers.md](Maintainers.md).
