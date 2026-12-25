"""Golden fixtures captured from a real engine (tests/fixtures/engine,
see tests/fixtures/README.md): per scenario the VM as the REST API returns
it (vm.xml, read by ovirtsdk4 like the agent does), the payload ISO the
engine attached (payload.img.gz) and its files (iso/)."""

import gzip
import json
import os
import shutil

import ovirtsdk4.readers  # noqa: F401 pylint: disable=unused-import
from ovirtsdk4 import reader

from ovirt_ovn_metadata_agent.datasource import rest

ROOT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    'fixtures',
)
ENGINE = os.path.join(ROOT, 'engine')
HOOK = os.path.join(ROOT, 'hook')

# Scenarios whose payload was rendered from the VM's own settings; in
# runonce it holds the Run Once settings, which REST does not show.
PLAIN = ('basic', 'full', 'static-openstack', 'static-eni', 'ignition')
ALL = PLAIN + ('runonce',)
# The scenarios set root password "secret".
ROOT_PASSWORD = {'full': 'secret', 'ignition': 'secret', 'runonce': 'secret'}


def path(scenario, *parts):
    return os.path.join(ENGINE, scenario, *parts)


def sdk_vm(scenario):
    """types.Vm as EngineClient.vm() returns it."""
    with open(path(scenario, 'vm.xml'), 'rb') as f:
        return reader.Reader.read(f.read())


def vm_data(scenario, **kwargs):
    return rest.vm_data(sdk_vm(scenario), **kwargs)


def iso_file(scenario, name, binary=False):
    """A file of the payload ISO (relative to iso/openstack), None if the
    ISO has none."""
    full = path(scenario, 'iso', 'openstack', name)
    if not os.path.exists(full):
        return None
    with open(full, 'rb' if binary else 'r') as f:
        return f.read()


def iso_json(scenario, name):
    text = iso_file(scenario, name)
    return json.loads(text) if text is not None else None


def iso_content(scenario):
    """{content/<n>: bytes} of the ISO."""
    base = path(scenario, 'iso', 'openstack', 'content')
    if not os.path.isdir(base):
        return {}
    result = {}
    for name in os.listdir(base):
        with open(os.path.join(base, name), 'rb') as f:
            result['content/' + name] = f.read()
    return result


def payload_image(scenario, directory):
    """The payload ISO unpacked into directory; its path."""
    target = os.path.join(str(directory), scenario + '.img')
    with gzip.open(path(scenario, 'payload.img.gz'), 'rb') as src:
        with open(target, 'wb') as dst:
            shutil.copyfileobj(src, dst)
    return target


def hook_xml(name='x86-payload.xml'):
    with open(os.path.join(HOOK, name)) as f:
        return f.read()
