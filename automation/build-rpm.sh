#!/bin/bash -e
#
# Builds the RPM on this EL host or container and checks it (as root):
#   automation/build-rpm.sh [install]
#
# - make rpm (PACKAGE_RPM_RELEASE, RELEASE_SUFFIX from the environment);
# - rpmlint with ovirt-ovn-metadata-agent.rpmlintrc, if rpmlint is there;
# - with "install": enables the dependency repositories
#   (automation/el-repos.sh), installs the RPM with dnf and runs the
#   installed agent.
#
# The RPMs are left in tmp.repos/RPMS/noarch and tmp.repos/SRPMS.
#
# Locally, in a container:
#   docker run --rm -v "$PWD":/src:ro quay.io/almalinuxorg/almalinux:9 \
#       bash -c 'cp -r /src /w && cd /w && automation/build-rpm.sh install'

# shellcheck disable=SC1091
. /etc/os-release
EL=${VERSION_ID%%.*}
cd "$(dirname "$0")/.."

if [ "$EL" -lt 9 ]; then
    macros=systemd
else
    macros=systemd-rpm-macros
fi
dnf install -y findutils gzip make python3-devel rpm-build sed tar "$macros"
# rpmlint is in BaseOS/AppStream on el8 and el9, in EPEL on el10.
dnf install -y rpmlint || true

make clean
make rpm
rpms=$(ls tmp.repos/RPMS/noarch/*.rpm tmp.repos/SRPMS/*.rpm)
rpm -qp --requires tmp.repos/RPMS/noarch/*.rpm
rpm -qlp tmp.repos/RPMS/noarch/*.rpm

if command -v rpmlint >/dev/null; then
    # rpmlint 1.x reads filters with -f, 2.x with -r.
    if rpmlint --help 2>&1 | grep -q -- '--rpmlintrc'; then
        filters=(-r ovirt-ovn-metadata-agent.rpmlintrc)
    else
        filters=(-f ovirt-ovn-metadata-agent.rpmlintrc)
    fi
    # shellcheck disable=SC2086
    rpmlint "${filters[@]}" $rpms
else
    echo 'rpmlint is not available: skipped'
fi

if [ "${1:-}" = install ]; then
    automation/el-repos.sh
    dnf install -y tmp.repos/RPMS/noarch/*.rpm
    ovirt-ovn-metadata-agent --help
    getent passwd ovirt-ovn-metadata
    # The vdsm hook reaches control.sock through the agent's group.
    id -nG vdsm | tr ' ' '\n' | grep -x ovirt-ovn-metadata
    stat -c '%a %U:%G %n' \
        /etc/ovirt-ovn-metadata-agent/ovirt-ovn-metadata-agent.conf \
        /etc/ovirt-ovn-metadata-agent/conf.d \
        /usr/libexec/vdsm/hooks/before_vm_start/50_ovirt_ovn_metadata
    # The hook imports the agent package on its own interpreter.
    hook_python=$(head -1 /usr/libexec/vdsm/hooks/before_vm_start/50_ovirt_ovn_metadata | cut -c3-)
    "$hook_python" -c 'import ovirt_ovn_metadata_agent.__main__, ovirt_ovn_metadata_agent.config'
    # Every module imports with the installed dependencies.
    "$hook_python" - <<'EOF'
import importlib
import pkgutil

import ovirt_ovn_metadata_agent as pkg

for mod in pkgutil.walk_packages(pkg.__path__, pkg.__name__ + '.'):
    importlib.import_module(mod.name)
print('imported', pkg.__name__, pkg.__version__)
EOF
fi
