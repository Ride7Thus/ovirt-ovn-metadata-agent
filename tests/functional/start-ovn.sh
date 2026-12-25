#!/bin/bash
# Start OVN central, OVS (userspace datapath) and ovn-controller in this
# container, as one hypervisor "chassis-1" attached to a local OVN SB.
set -e

ovn_ctl=/usr/share/ovn/scripts/ovn-ctl
ovs_ctl=/usr/share/openvswitch/scripts/ovs-ctl

mkdir -p /run/netns

$ovn_ctl --db-nb-create-insecure-remote=yes \
    --db-sb-create-insecure-remote=yes start_northd
ovn-sbctl set-connection ptcp:6642:127.0.0.1

$ovs_ctl --no-ovs-vswitchd --system-id=chassis-1 start
ovs-vswitchd --pidfile --detach --log-file \
    unix:/var/run/openvswitch/db.sock

ovs-vsctl --may-exist add-br br-int \
    -- set Bridge br-int datapath_type=netdev fail-mode=secure \
       other-config:disable-in-band=true
ovs-vsctl set Open_vSwitch . \
    external_ids:system-id=chassis-1 \
    external_ids:ovn-remote=tcp:127.0.0.1:6642 \
    external_ids:ovn-encap-type=geneve \
    external_ids:ovn-encap-ip=127.0.0.1 \
    external_ids:ovn-bridge=br-int \
    external_ids:ovn-bridge-datapath-type=netdev

$ovn_ctl start_controller

for _ in $(seq 30); do
    if ovn-sbctl --bare --columns=name find Chassis name=chassis-1 | grep -q .
    then
        echo "ovn ready"
        break
    fi
    sleep 1
done

if [ "$#" -gt 0 ]; then
    exec "$@"
fi
exec tail -F /var/log/ovn/ovn-controller.log
