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

The test creates and deletes the logical switch `func-meta-net`, the namespace `func-vm1` and
the OVS port `func-vm1-h`.
