"""vendor_data.json and vendor_data2.json: static JSON files of the
administrator ([VENDORDATA] static-dir, like Nova's StaticJSON) with the
cloud-init parts of packages, and the answers of services
([VENDORDATA] dynamic-targets and target files, like Nova's
DynamicJSON)."""

from email.mime.text import MIMEText

from .. import constants as c


def named_part(name, part):
    """A cloud-init part as a MIME document with the file name name (see
    constants.VENDOR_DATA_PART_SUBTYPE). A part that is not a string, is
    MIME already or cannot be encoded is returned as it is."""
    if not isinstance(part, str):
        return part
    head = part[: c.VENDOR_DATA_MIME_SCAN].lower()
    if c.VENDOR_DATA_MIME_MARK in head:
        return part
    try:
        part.encode('ascii')
        charset = 'us-ascii'
    except UnicodeEncodeError:
        charset = 'utf-8'
    try:
        message = MIMEText(part, c.VENDOR_DATA_PART_SUBTYPE, charset)
    except UnicodeEncodeError:
        return part
    message.add_header('Content-Disposition', 'attachment', filename=name)
    return message.as_string()


def named_parts(prefix, value):
    """cloud_init_parts(value), each named <prefix>-<n> (from 1)."""
    return [
        named_part('%s-%d' % (prefix, number), part)
        for number, part in enumerate(cloud_init_parts(value), 1)
    ]


def cloud_init_parts(value):
    """The "cloud-init" value of vendor data as a list of parts (cloud-init
    takes a string or a list of parts)."""
    if value is None:
        return []
    if isinstance(value, list):
        return list(value)
    return [value]


def deep_merge(base, update):
    """base with update merged in: nested dicts are merged, any other
    value of update replaces the one of base. Neither argument changes."""
    result = dict(base)
    for key, value in update.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result
