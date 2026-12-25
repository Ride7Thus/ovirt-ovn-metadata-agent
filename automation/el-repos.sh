#!/bin/bash -e
#
# Enables the repositories of the agent's dependencies on an EL host or
# container (as root):
#   el8   centos-release-ovirt45 (oVirt 4.5, OpenStack yoga, NFV OVS); the
#         CentOS 8 Stream mirrors are closed, its repositories are moved to
#         vault.centos.org
#   el9   centos-release-ovirt45
#   el10  the oVirt master snapshot COPR (ovirt-release-master), EPEL, CRB

# shellcheck disable=SC1091
. /etc/os-release
EL=${VERSION_ID%%.*}

dnf install -y dnf-plugins-core

case "$EL" in
8)
    dnf config-manager --set-enabled powertools
    dnf install -y centos-release-ovirt45
    # mirrorlist=...&repo=<sig>-<name> -> vault.centos.org/8-stream/<sig>/<arch>/<name>/
    # ($basearch and $releasever are dnf variables)
    # shellcheck disable=SC2016
    sed -i -E \
        -e 's|^mirrorlist=https?://mirrorlist\.centos\.org/?\?.*repo=([a-z]+)-([^&]+)$|baseurl=https://vault.centos.org/8-stream/\1/$basearch/\2/|' \
        -e 's|^mirrorlist=https://mirrorlist\.ovirt\.org/mirrorlist-ovirt-4\.5-el\$releasever$|baseurl=https://resources.ovirt.org/pub/ovirt-4.5/rpm/el$releasever/|' \
        /etc/yum.repos.d/CentOS-*.repo
    ;;
9)
    dnf config-manager --set-enabled crb
    dnf install -y centos-release-ovirt45
    ;;
*)
    dnf install -y epel-release
    dnf config-manager --set-enabled crb
    if [ "$ID" = centos ]; then
        chroot=centos-stream-$EL-$(uname -m)
    else
        chroot=rhel-$EL-$(uname -m)
    fi
    dnf copr enable -y ovirt/ovirt-master-snapshot "$chroot"
    dnf install -y ovirt-release-master
    ;;
esac
