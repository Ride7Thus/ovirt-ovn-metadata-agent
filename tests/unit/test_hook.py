import importlib.util
import os
import sys
import xml.dom.minidom
from unittest import mock

import pytest

from . import engine_fixtures as fx

HOOK_PATH = os.path.join(
    os.path.dirname(os.path.dirname(fx.ROOT)),
    'vdsm_hooks',
    'ovirt_ovn_metadata_hook.py',
)
VM_ID = '34f1a248-f425-4b85-b2c0-ca428b7945e4'
PAYLOAD = '/run/vdsm/payload/%s.img' % VM_ID
MAC = '56:6f:83:94:00:0c'


def hook_module():
    spec = importlib.util.spec_from_file_location(
        'ovirt_ovn_metadata_hook', HOOK_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hook = hook_module()


def domxml(text=None):
    return xml.dom.minidom.parseString(text or fx.hook_xml())


def answer(**kwargs):
    result = {'metadata': True, 'eject_iso': True, 'dmi_field': 'asset'}
    result.update(kwargs)
    return lambda request: result


def entries(doc, section):
    sysinfo = doc.getElementsByTagName('sysinfo')[0]
    nodes = sysinfo.getElementsByTagName(section)
    if not nodes:
        return {}
    return dict(
        (e.getAttribute('name'), e.firstChild.nodeValue)
        for e in nodes[0].getElementsByTagName('entry')
    )


def cdrom_sources(doc):
    result = []
    for disk in doc.getElementsByTagName('disk'):
        if disk.getAttribute('device') == 'cdrom':
            sources = disk.getElementsByTagName('source')
            result.append(sources[0].getAttribute('file') if sources else None)
    return result


def test_reads_the_domain():
    doc = domxml()
    assert hook.vm_id(doc) == VM_ID
    assert hook.arch(doc) == 'x86_64'
    assert hook.macs(doc) == [MAC]
    disk, source = hook.payload_source(doc)
    assert source.getAttribute('file') == PAYLOAD


def test_request():
    seen = []

    def ask(request):
        seen.append(request)
        return {'metadata': False}

    assert not hook.process(domxml(), ask=ask)
    assert seen == [
        {
            'op': 'vm_start',
            'vm_id': VM_ID,
            'macs': [MAC],
            'payload_iso': PAYLOAD,
        }
    ]


def test_metadata_eject_asset():
    doc = domxml()
    assert hook.process(doc, ask=answer())
    assert entries(doc, 'chassis') == {'asset': 'OpenStack Compute'}
    assert entries(doc, 'system')['product'] == 'RHEL'
    # The payload CD-ROM is left empty like the other one, which is
    # untouched: <source> stays (vdsm needs it to restore from
    # hibernation), with its other attributes and seclabel.
    assert cdrom_sources(doc) == ['', '']
    payload_disk, empty_disk = [
        d
        for d in doc.getElementsByTagName('disk')
        if d.getAttribute('device') == 'cdrom'
    ]
    assert payload_disk.toxml().replace('sdb', 'sdX').replace(
        'ua-8b57147e-a0c6-4199-987c-eb63cbb9832e', 'ALIAS'
    ) == empty_disk.toxml().replace('sdc', 'sdX').replace(
        'ua-0a43c066-c050-491a-8094-1f0a6e1da1c8', 'ALIAS'
    )


def test_metadata_product_keep_iso():
    doc = domxml()
    assert hook.process(doc, ask=answer(eject_iso=False, dmi_field='product'))
    assert entries(doc, 'system')['product'] == 'OpenStack Compute'
    assert entries(doc, 'chassis') == {}
    assert cdrom_sources(doc) == [PAYLOAD, '']


def test_existing_asset_replaced():
    text = fx.hook_xml().replace(
        '</sysinfo>',
        '<chassis><entry name="asset">old</entry></chassis></sysinfo>',
    )
    doc = domxml(text)
    assert hook.process(doc, ask=answer())
    assert entries(doc, 'chassis') == {'asset': 'OpenStack Compute'}


@pytest.mark.parametrize(
    'reply',
    [{'metadata': False}, {'error': 'x'}, None, ['metadata']],
)
def test_no_metadata_leaves_domain(reply):
    doc = domxml()
    before = doc.toxml()
    assert not hook.process(doc, ask=lambda request: reply)
    assert doc.toxml() == before


@pytest.mark.parametrize('error', [OSError(2, 'missing'), ValueError('json')])
def test_agent_unavailable(error):
    def ask(request):
        raise error

    doc = domxml()
    before = doc.toxml()
    assert not hook.process(doc, ask=ask)
    assert doc.toxml() == before


def test_mode_off_and_other_arch():
    ask = mock.Mock()
    assert not hook.process(domxml(), mode='off', ask=ask)
    text = fx.hook_xml().replace('arch="x86_64"', 'arch="ppc64le"')
    assert not hook.process(domxml(text), ask=ask)
    ask.assert_not_called()


def test_no_sysinfo():
    start = fx.hook_xml().index('<sysinfo')
    end = fx.hook_xml().index('</sysinfo>') + len('</sysinfo>')
    text = fx.hook_xml()[:start] + fx.hook_xml()[end:]
    doc = domxml(text)
    assert not hook.process(doc, ask=answer())
    assert cdrom_sources(doc) == [PAYLOAD, '']


def test_no_payload_cdrom():
    text = fx.hook_xml().replace(PAYLOAD, '/rhev/data-center/some.iso')
    seen = []

    def ask(request):
        seen.append(request)
        return {'metadata': True, 'eject_iso': True}

    doc = domxml(text)
    assert hook.process(doc, ask=ask)
    assert seen[0]['payload_iso'] is None
    assert cdrom_sources(doc) == ['/rhev/data-center/some.iso', '']


@pytest.mark.parametrize(
    'path, expected',
    [
        (PAYLOAD, True),
        ('/var/run/vdsm/payload/x.img', True),
        ('PAYLOAD:', True),
        ('/rhev/x.iso', False),
        ('', False),
    ],
)
def test_is_payload_path(path, expected):
    assert hook.is_payload_path(path) is expected


def test_control_socket_from_env(monkeypatch):
    monkeypatch.setenv('OVIRT_OVN_METADATA_CONTROL_SOCKET', '/x/c.sock')
    assert hook.control_socket() == '/x/c.sock'


def test_control_socket_default(monkeypatch, tmpdir):
    monkeypatch.delenv('OVIRT_OVN_METADATA_CONTROL_SOCKET', raising=False)
    monkeypatch.setattr(
        hook.c, 'MAIN_CONF_FILE', str(tmpdir.join('missing.conf'))
    )
    assert hook.control_socket() == os.path.join(
        hook.c.DEFAULT_STATE_DIR, 'control.sock'
    )


def run_main(monkeypatch, mode, process_result=True):
    hooking = mock.Mock(spec=['read_domxml', 'write_domxml'])
    hooking.read_domxml.return_value = domxml()
    monkeypatch.setitem(sys.modules, 'hooking', hooking)
    if mode is None:
        monkeypatch.delenv('ovn_metadata', raising=False)
    else:
        monkeypatch.setenv('ovn_metadata', mode)
    process = mock.Mock(return_value=process_result)
    monkeypatch.setattr(hook, 'process', process)
    hook.main()
    return hooking, process


def test_main_writes_changed_domain(monkeypatch):
    hooking, process = run_main(monkeypatch, None)
    assert process.call_args[0][1] == 'auto'
    hooking.write_domxml.assert_called_once()


def test_main_unchanged_domain(monkeypatch):
    hooking, _ = run_main(monkeypatch, 'on', process_result=False)
    hooking.write_domxml.assert_not_called()


def test_main_off(monkeypatch):
    hooking, process = run_main(monkeypatch, ' OFF ')
    process.assert_not_called()
    hooking.read_domxml.assert_not_called()


def test_main_unknown_mode(monkeypatch):
    _, process = run_main(monkeypatch, 'maybe')
    assert process.call_args[0][1] == 'auto'


def test_main_without_agent_package(monkeypatch):
    monkeypatch.setattr(hook, 'c', None)
    monkeypatch.setitem(sys.modules, 'hooking', None)
    hook.main()
