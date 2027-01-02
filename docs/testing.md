# Testing

How to test ovirt-ovn-metadata-agent and what each level needs. The first four levels run on
a developer machine or in CI; the last one needs an oVirt setup.

| Level | What it covers | Needs |
|---|---|---|
| [Unit tests](#1-unit-tests) | rendering, identity, configuration, haproxy configuration, reconciler, hook, engine client; OVS, OVN, netlink and the engine are mocked | Python 3, tox |
| [Unit tests on EL](#2-unit-tests-on-the-target-distributions) | the same on the Python and libraries the RPM runs with (3.6 on el8, 3.9 on el9, 3.12 on el10) | docker or podman |
| [Functional tests](#3-functional-tests) | the agent with real OVN, OVS and haproxy on one "host": namespaces, ports, haproxy, identity, the vdsm hook, recovery | docker or podman, privileged containers |
| [Package](#4-package) | RPM build, rpmlint, installation with the dependencies, imports | docker or podman |
| [End to end](#5-end-to-end-on-an-ovirt-setup) | real VMs with cloud-init on an oVirt host, SELinux, upgrade and removal of the package | an oVirt engine, a host, a cloud image |

CI (`.github/workflows/`) runs the first four on every pull request.

## 1. Unit tests

```bash
tox                       # flake8, pylint, black, unit tests (py3)
tox -e py3 -- -k vendor   # a subset
```

tox installs the libraries from PyPI (`requirements.txt`, `test-requirements.txt`). Code must
stay compatible with Python 3.6: no dataclasses, walrus operator, `str.isascii` or
`asyncio.run`.

## 2. Unit tests on the target distributions

The libraries of the distribution, as the RPM uses them (this is what the `unit-tests` job of
CI does):

```bash
for image in quay.io/rockylinux/rockylinux:8 quay.io/almalinuxorg/almalinux:9 \
             quay.io/almalinuxorg/almalinux:10; do
    docker run --rm -v "$PWD":/src:ro "$image" bash -c \
        'cp -r /src /w && cd /w && automation/install-test-deps.sh &&
         python3 -m pytest -q -p no:cacheprovider tests/unit'
done
```

[automation/install-test-deps.sh](../automation/install-test-deps.sh) enables the
repositories of an oVirt host ([automation/el-repos.sh](../automation/el-repos.sh)) and
installs the dependencies with dnf. A quicker el8 image with pip-installed libraries:
[tests/el8/Containerfile](../tests/el8/Containerfile).

## 3. Functional tests

```bash
OVN_NEIGH_WAIT=3 tests/functional/run.sh   # CONTAINER_CMD=podman for podman
```

A privileged container with OVN central, OVS (userspace datapath, no kernel module needed) and
ovn-controller; a "VM" is a network namespace with a port in `br-int`. Details and the list of
checks: [tests/functional/README.md](../tests/functional/README.md).

## 4. Package

```bash
docker run --rm -v "$PWD":/src:ro quay.io/almalinuxorg/almalinux:9 \
    bash -c 'cp -r /src /w && cd /w && automation/build-rpm.sh install'
```

[automation/build-rpm.sh](../automation/build-rpm.sh) runs `make rpm`, rpmlint with
[ovirt-ovn-metadata-agent.rpmlintrc](../ovirt-ovn-metadata-agent.rpmlintrc) (rpmlint is not
in el10 BaseOS/AppStream and is skipped there), then `dnf install` of the package with its
dependencies and an import of every module on the interpreter of the hook. The RPMs are left
in `tmp.repos/`. The package is noarch, so a container of the machine's own architecture is
enough; CI builds on x86_64.

## 5. End to end on an oVirt setup

### What you need

- **oVirt engine 4.5** with **ovirt-provider-ovn 1.3.0** or newer as its external network
  provider.
- **An OVN network with metadata enabled**: a network of the provider without a physical
  network, with an IPv4 subnet and `ovn_metadata_enabled: true`. Set the flag through the
  provider's API (`PUT /v2.0/networks/<id>`), for all new networks with
  `[METADATA] ovn-metadata-enabled-default=true` of the provider, or for existing networks
  with `ovn_metadata_sync.py --enable` on the provider's machine. The provider then creates the
  metadata port and the DHCP route to `169.254.169.254`.
- **A host** (el8, el9 or el10) in a cluster that uses this provider, with vdsm and
  `ovirt-provider-ovn-driver`, SELinux in enforcing mode. A host without hardware
  virtualization (a nested VM without KVM) can run VMs with QEMU emulation (vdsm
  `fake_kvm_support`): slow, but enough for small cloud images. Two hosts are needed to test
  migration.
- **The package** installed and configured on the host as in the [README](../README.md#installation),
  including the engine service account. For the checks below set `log-level=DEBUG` in a file of
  `conf.d/`: it enables `GET /_debug/identity`, which shows how the agent identified the
  caller.
- **Guest images** with cloud-init, uploaded as disks: a cloud image such as Debian 12
  `genericcloud`, CentOS Stream or Fedora Cloud; optionally CirrOS for quick `curl` checks and
  Fedora CoreOS (OpenStack variant) for Ignition.
- **Access to the guests**: an SSH key and a password set through Initial Run, and the serial
  console of the VM, since a guest without working metadata has no network configuration to
  reach.

Keep credentials in files readable only by you and pass them by file or stdin; do not put
them in command lines, logs or the repository.

### Scenarios

Start a new VM for each group, with Initial Run (cloud-init) unless noted. Record the time
before the first step: the SELinux check uses it.

| # | Scenario | Expected |
|---|---|---|
| 1 | First start of a VM with Initial Run: host name, user, SSH key, root password, custom script | the hook log line in vdsm.log ends with `rc=0`; in the guest `cloud-id` is `openstack`, `cloud-init status` is `done`, the custom script ran; `curl http://169.254.169.254/openstack/latest/meta_data.json` returns the VM's `uuid`, `name`, `hostname`, keys |
| 2 | Root password | `user_data` contains it within `root-password-window` seconds after the start and not after it (`root-password-exposure=boot-window`) |
| 3 | Run Once with different initialization | the guest gets the data of Run Once (taken from the payload ISO) |
| 4 | Engine unreachable during a start (block it on the host) | data from the payload copy; without a copy `503`, and cloud-init retries |
| 5 | EC2: `datasource_list: [Ec2]` in the guest, `cloud-init clean --logs`, reboot | `cloud-id` is `ec2`; the agent's journal shows `404` for newer versions, then `/2009-04-04/...` |
| 6 | IMDSv2 with `imdsv2=optional`, then `required` | optional: request with a valid / invalid / no token gives 200 / 401 / 200; `PUT` of a token with `X-Forwarded-For` 403, without TTL 400; required: no token 401 |
| 7 | vendor_data: `default.json`, a script in `/usr/lib/.../vendor-data.d/`, a target on a unix socket | both scripts run in the guest (`/var/lib/cloud/instance/scripts/vendor/`); a link to `/dev/null` in `/etc/...` turns a part off |
| 8 | EC2 branches of a test provider on a unix socket (`ec2-meta.d/`) | `latest/meta-data/<path>` follows the provider's answer within `cache-ttl`; `404` for VMs the provider does not know |
| 9 | meta: custom properties, tags, JSON in Description and Comment | `meta` in `meta_data.json` and `tags/instance/` in EC2 follow `meta-sources`; invalid JSON is ignored with one warning |
| 10 | Forged headers: `curl -H 'X-oVirt-Network-ID: ...'` from the guest | ignored, `/_debug/identity` shows the real network, IP and MAC |
| 11 | `kill -9` of a haproxy | the agent restarts it |
| 12 | `systemctl restart ovirt-ovn-metadata-agent` | haproxy keeps its pid, the journal says `Adopted haproxy` |
| 13 | Stop and remove a VM | after `teardown-grace` its payload copy is removed; the network's namespace and haproxy go when no VM of the network is left on the host (`provision-mode=local-vms`) |
| 14 | Live migration (two hosts) | the VM keeps getting metadata on the new host |
| 15 | Upgrade: install a build with a higher release (`make rpm PACKAGE_RPM_RELEASE=<n>`) | the agent restarts, haproxy keeps its pid, `/etc` is kept |
| 16 | `dnf remove ovirt-ovn-metadata-agent` | no `ovnmeta-*` and `ovnsvc-*` namespaces, `ovm*` and `ovp*` OVS ports or haproxy of the agent; `/run/ovirt-ovn-metadata-agent` is gone; `/etc/ovirt-ovn-metadata-agent/conf.d` and `engine.secret` stay |
| 17 | SELinux | `ausearch -m avc,user_avc -ts <start time>` finds nothing |

Useful on the host while testing:

```bash
ovirt-ovn-metadata-agent status
journalctl -u ovirt-ovn-metadata-agent -f
journalctl -t haproxy-ovn-metadata-<network id>
grep 50_ovirt_ovn_metadata /var/log/vdsm/vdsm.log
ip netns; ovs-vsctl list-ports br-int | grep ^ovm
```

The haproxy configurations in `/run/ovirt-ovn-metadata-agent/` contain the per-network key:
do not paste them into issues or logs.

### Cleaning up

Remove the test VMs and their disks, the test drop-ins in `/etc` and `/usr/lib`, test
services, and set `log-level` back.

## 6. Golden fixtures

The renderers are compared with data captured from a real engine: VM representations from
the REST API and the payload ISOs that vdsm built. To refresh them from your own setup, see
[tests/fixtures/README.md](../tests/fixtures/README.md). The capture script replaces the
addresses and names of the environment with placeholders; check the diff for anything else of
your environment before committing.
