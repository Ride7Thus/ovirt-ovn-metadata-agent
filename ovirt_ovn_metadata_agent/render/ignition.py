"""Port of the engine's IgnitionHandler.

The custom script is an Ignition config; the VM's hostname and user are
merged into it unless it already sets them, and ignition.version is added
if missing (the engine takes it from osinfo: 2.3.0 for rhcos_x64).

Differences from the engine, all for inputs the engine mishandles:
- a user "exists" if any passwd.users entry has exactly that name (the
  engine looks at the first entry only, by substring);
- an existing storage or passwd object keeps its other keys;
- without a root password the user gets no passwordHash (the engine
  fails); a root password is only known from the payload ISO, the REST API
  masks it.
"""

import collections
import json

from .. import constants as c
from . import RenderError

HOSTNAME_PATH = c.IGNITION_HOSTNAME_PATH


def _load(custom_script):
    text = custom_script if custom_script else '{}'
    try:
        data = json.loads(text, object_pairs_hook=collections.OrderedDict)
    except ValueError as e:
        raise RenderError('Ignition custom script is not JSON: %s' % e)
    if not isinstance(data, dict):
        raise RenderError('Ignition custom script is not a JSON object')
    return data


def _with_version(data, version):
    ignition = data.get('ignition')
    if isinstance(ignition, dict) and 'version' in ignition:
        return data
    section = collections.OrderedDict(
        ignition if isinstance(ignition, dict) else {}
    )
    section['version'] = version
    result = collections.OrderedDict([('ignition', section)])
    result.update((k, v) for k, v in data.items() if k != 'ignition')
    return result


def _section_list(data, section, key):
    """data[section][key] as a list, created if missing."""
    outer = data.get(section)
    if not isinstance(outer, dict):
        outer = collections.OrderedDict()
        data[section] = outer
    inner = outer.get(key)
    if not isinstance(inner, list):
        inner = []
        outer[key] = inner
    return inner


def _has_hostname(data):
    files = (data.get('storage') or {}).get('files') or []
    return any(
        isinstance(f, dict) and f.get('path') == HOSTNAME_PATH for f in files
    )


def _has_user(data, name):
    users = (data.get('passwd') or {}).get('users') or []
    return any(isinstance(u, dict) and u.get('name') == name for u in users)


def render(vm, root_password=None, version='2.3.0'):
    """The Ignition config (compact JSON) for vm: VmData; version is added
    if the custom script has none ([METADATA] ignition-version)."""
    data = _with_version(_load(vm.custom_script), version)
    if vm.hostname and not _has_hostname(data):
        _section_list(data, 'storage', 'files').append(
            collections.OrderedDict(
                [
                    ('filesystem', 'root'),
                    ('path', HOSTNAME_PATH),
                    ('mode', 420),
                    ('contents', {'source': 'data:,' + vm.hostname}),
                ]
            )
        )
    if vm.user_name and not _has_user(data, vm.user_name):
        user = collections.OrderedDict([('name', vm.user_name)])
        if root_password:
            user['passwordHash'] = root_password
        if vm.ssh_keys:
            user['sshAuthorizedKeys'] = list(vm.ssh_keys)
        _section_list(data, 'passwd', 'users').append(user)
    return json.dumps(data, separators=(',', ':'))


def strip_password(user_data, user_name=None):
    """An Ignition user_data without passwordHash of user_name (of every
    user if user_name is None); other text returned unchanged."""
    try:
        data = json.loads(user_data, object_pairs_hook=collections.OrderedDict)
    except (TypeError, ValueError):
        return user_data
    if not isinstance(data, dict):
        return user_data
    changed = False
    for user in (data.get('passwd') or {}).get('users') or []:
        if not isinstance(user, dict) or 'passwordHash' not in user:
            continue
        if user_name is None or user.get('name') == user_name:
            del user['passwordHash']
            changed = True
    if not changed:
        return user_data
    return json.dumps(data, separators=(',', ':'))


def password_of(user_data, user_name=None):
    """passwordHash of user_name (of the last user having one if None) in
    an Ignition user_data, None if absent."""
    try:
        data = json.loads(user_data)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    found = None
    for user in (data.get('passwd') or {}).get('users') or []:
        if not isinstance(user, dict) or not user.get('passwordHash'):
            continue
        if user_name is None or user.get('name') == user_name:
            found = user['passwordHash']
    return found
