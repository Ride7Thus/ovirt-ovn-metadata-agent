# Functional tests

They test the agent with real OVS, OVN and haproxy on a single "host". They do not run by
default (`OVN_FUNCTIONAL=1` and root are required).

## Running in a container

```bash
tests/functional/run.sh            # docker; CONTAINER_CMD=podman for podman
tests/functional/run.sh -k identity
OVN_NEIGH_WAIT=5 tests/functional/run.sh   # do not wait a minute in the neighbour check
```

`run.sh` builds the image from `Containerfile` (CentOS Stream 9, OVN 24.03, OVS 3.3, haproxy)
and runs it with `--privileged`. Inside, `start-ovn.sh` starts OVN central, OVS and
ovn-controller (chassis `chassis-1`). The bridge `br-int` uses the userspace datapath
(`netdev`), so the openvswitch kernel module is not needed. This datapath has a quirk: it reads
frames from veth through AF_PACKET without a computed checksum. So the test turns off `tx`
offload on the veth ends inside the namespaces (`ethtool -K … tx off`). A real host with the
kernel datapath does not need this.

## What is tested

1. `Datapath_Binding.external_ids:logical-switch` is the network id.
2. Once the VM port is bound to the chassis, `ovnmeta-<id>`, the port `ovm…0` in `br-int` with
   `iface-id=ovnmeta-<id>` and haproxy appear.
3. `curl http://169.254.169.254/_debug/identity` from the "VM" namespace returns its network,
   IP, MAC, port and `vnic_id`.
4. Forged `X-oVirt-*` headers from the "VM" are replaced with the real ones.
5. The namespace's neighbour table has the entry "VM IP → VM MAC", a minute later too.
6. `kill -9` of haproxy → the agent restarts it.
7. Agent restart → haproxy keeps running with the same pid, the key is taken from its
   configuration.
8. `status` shows the network and the Southbound connection.
9. The version lists of `/openstack` and `/latest` are served without the engine.
10. The real vdsm hook (`vdsm_hooks/`) on `tests/fixtures/hook/x86-payload.xml` with the "VM"
    MAC asks the agent through `control.sock`. The agent copies the payload ISO of the `full`
    scenario (`tests/fixtures/engine/full/payload.img.gz`) to `state/payload/<vm>` (`0700`).
    The hook sets `OpenStack Compute` in DMI and removes the ISO from the CD-ROM.
11. The engine is unreachable (`[ENGINE] url` points to `engine.invalid`): `meta_data.json`,
    `user_data` (with the password within the window, without locking the datasource) and the
    EC2 `meta-data` come from the payload copy.
12. The VM port is deleted → after `teardown-grace` the namespace, haproxy and the OVS port are
    removed.

`test_service_proxy.py`, a network with a service proxy port and an echo server as the target:

1. Without a metadata port only `ovnsvc-<id>`, `ovp…0` and the proxy's haproxy appear.
2. Data passes unchanged; other ports of the service proxy IP and the target's own address are not
   reachable from the "VM", even with a default route to the service proxy.
3. Connections above `max-connections-per-source` are closed, the others go on.
4. An idle connection survives an agent restart. It is left alone for `SERVICE_IDLE_WAIT` seconds
   (10); `SERVICE_IDLE_WAIT=3900 tests/functional/run.sh -k idle` checks more than an hour.
5. Keepalive drops the connection of a "VM" that vanished and keeps that of an idle one.
6. `kill -9` of haproxy → the agent restarts it.
7. A metadata port added and removed beside it does not touch open connections.
8. A new `ovirt_service_proxy_port` → the new port works, the old one is closed.
9. `sni-targets`, two TLS servers with their own certificates: each name leads to its server, also
   with a ClientHello cut into pieces or larger than 8 KB; other names, no name and no TLS lead to
   the target or, without a target, to a closed connection.
10. `status` shows the targets and the network; `cleanup` and the deletion of the network remove
    everything.

The image installs the agent's dependencies with pip: pyroute2 0.9, pycdlib, ovirtsdk4. The
netlink code with pyroute2 0.6 of el8 is tested separately, in a privileged container from
`tests/el8/Containerfile`.

## Outside a container

On a host with OVS, ovn-controller and access to NB/SB (`ovn-nbctl`, `ovn-sbctl` without
parameters):

```bash
sudo OVN_FUNCTIONAL=1 OVN_CHASSIS=$(ovs-vsctl get Open_vSwitch . external_ids:system-id | tr -d '"') \
    python3 -m pytest -v tests/functional
```

The tests create and delete the logical switches `func-meta-net` and `func-svc-net`, the
namespaces `func-vm1` and `func-vm2`, the OVS ports `func-vm1-h` and `func-vm2-h`, and the address
`192.0.2.10` on `lo`. They run an agent of their own, whose `cleanup` removes the namespaces and
ports of any other agent on the host: stop it first and do not use a host with working VMs.
