"""What the guest gets: cloud-init and Ignition data rendered from VmData,
and the OpenStack and EC2 metadata documents built from it."""


class RenderError(Exception):
    """The VM settings can not be rendered (e.g. an invalid Ignition custom
    script)."""
