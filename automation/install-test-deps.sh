#!/bin/bash -e
#
# Installs the agent's dependencies from the EL repositories (the versions
# the RPM runs with) and pytest, to run the unit tests on the system python3
# of this EL host or container (as root):
#   automation/install-test-deps.sh
#   python3 -m pytest tests/unit

cd "$(dirname "$0")/.."
automation/el-repos.sh

dnf install -y \
    python3 \
    python3-jinja2 \
    python3-ovirt-engine-sdk4 \
    python3-ovsdbapp \
    python3-pycdlib \
    python3-pyroute2 \
    python3-pytest \
    python3-pyyaml
