#!/bin/bash
# Build the functional test image and run tests/functional in a privileged
# container. Extra arguments go to pytest.
#   CONTAINER_CMD=podman tests/functional/run.sh -k identity
set -e

here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
cmd=${CONTAINER_CMD:-docker}
image=${IMAGE:-ovirt-ovn-metadata-agent-functional}

$cmd build -t "$image" -f "$here/Containerfile" "$here"
exec $cmd run --rm --privileged \
    -e OVN_FUNCTIONAL=1 \
    -e PYTHONDONTWRITEBYTECODE=1 \
    -e OVN_NEIGH_WAIT="${OVN_NEIGH_WAIT:-60}" \
    -e SERVICE_IDLE_WAIT="${SERVICE_IDLE_WAIT:-10}" \
    -v "$root":/src:ro -w /src \
    "$image" /usr/local/bin/start-ovn.sh \
    python3 -m pytest -v -s -p no:cacheprovider tests/functional "$@"
