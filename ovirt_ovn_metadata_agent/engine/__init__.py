"""Access to oVirt Engine through its Python SDK (ovirtsdk4)."""


def enum_value(value):
    """The string of an SDK enum (types.BootProtocol.STATIC -> 'static'),
    None stays None."""
    if value is None:
        return None
    return getattr(value, 'value', value)


def ref_id(obj):
    """The id of an SDK link object (vm.cluster, vm.template), None if
    absent."""
    return getattr(obj, 'id', None) if obj is not None else None
