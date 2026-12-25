import base64
import datetime
import json

import pytest
import yaml

from ovirt_ovn_metadata_agent import constants
from ovirt_ovn_metadata_agent.datasource import model
from ovirt_ovn_metadata_agent.render import RenderError
from ovirt_ovn_metadata_agent.render import cloudinit
from ovirt_ovn_metadata_agent.render import ec2
from ovirt_ovn_metadata_agent.render import ignition
from ovirt_ovn_metadata_agent.render import openstack

from . import engine_fixtures as fx

VM_ID = '74511157-0c46-4e88-b589-a9634b4b0cd1'


def make_vm(**kwargs):
    values = dict((field, None) for field in model.VmData._fields)
    values.update(
        vm_id=VM_ID,
        name='vm',
        hostname='vm',
        ssh_keys=[],
        nic_configurations=[],
        run_once=False,
        is_ignition=False,
    )
    values.update(kwargs)
    return model.VmData(**values)


def nic(name='eth0', **kwargs):
    values = dict((field, None) for field in model.NicConfig._fields)
    values.update(name=name, on_boot=True)
    values.update(kwargs)
    return model.NicConfig(**values)


# Golden: what the agent renders from REST equals the engine's ISO.


@pytest.mark.parametrize('scenario', fx.PLAIN)
def test_golden_meta_data(scenario):
    vm = fx.vm_data(scenario)
    meta, _, _, _ = cloudinit.render(vm, fx.ROOT_PASSWORD.get(scenario))
    expected = fx.iso_json(scenario, 'latest/meta_data.json')
    expected.pop('uuid')
    assert meta == expected


@pytest.mark.parametrize('scenario', fx.PLAIN)
def test_golden_user_data(scenario):
    vm = fx.vm_data(scenario)
    _, user_data, _, _ = cloudinit.render(vm, fx.ROOT_PASSWORD.get(scenario))
    expected = fx.iso_file(scenario, 'latest/user_data')
    if vm.is_ignition:
        assert json.loads(user_data) == json.loads(expected)
        return
    # Same document as the engine's without its datasource lock; the
    # engine's key order is that of a Java map.
    stripped = cloudinit.strip_datasource_lock(expected)
    assert yaml.safe_load(user_data) == yaml.safe_load(stripped)
    ours = cloudinit.top_level_blocks(user_data.split('\n'))
    theirs = cloudinit.top_level_blocks(stripped.split('\n'))
    assert sorted(k for k, _, _ in ours) == sorted(k for k, _, _ in theirs)


@pytest.mark.parametrize('scenario', fx.PLAIN)
def test_golden_network_data_and_files(scenario):
    _, _, network_data, files = cloudinit.render(fx.vm_data(scenario))
    assert network_data == fx.iso_json(scenario, 'latest/network_data.json')
    assert files == fx.iso_content(scenario)


def test_golden_vm_data_fields():
    vm = fx.vm_data(
        'full', cluster_name='c', datacenter_id='dc', datacenter_name='DC'
    )
    assert vm.hostname == 'full-vm'
    assert vm.user_name == 'clouduser'
    assert vm.timezone == 'Europe/Moscow'
    assert vm.regenerate_ssh_keys is True
    assert len(vm.ssh_keys) == 2
    assert vm.custom_script.startswith('write_files:')
    assert not vm.is_ignition and not vm.run_once
    assert (vm.cluster_name, vm.datacenter_id) == ('c', 'dc')


def test_golden_nic_configurations():
    vm = fx.vm_data('static-openstack')
    assert vm.cloud_init_network_protocol == 'openstack_metadata'
    eth0, eth1 = vm.nic_configurations
    assert (eth0.boot_protocol, eth0.ip, eth0.gateway) == (
        'static',
        '10.99.0.50',
        '10.99.0.1',
    )
    assert eth1.boot_protocol == 'dhcp'


def test_golden_ignition_vm():
    vm = fx.vm_data('ignition')
    assert vm.os_type == 'rhcos_x64'
    assert vm.is_ignition
    # Not an Ignition OS type, but the custom script is an Ignition config.
    assert fx.vm_data('ignition', ignition_os_types=()).is_ignition
    assert fx.vm_data('full', ignition_os_types=('other_linux',)).is_ignition


def test_golden_run_once_differs_from_rest():
    """REST shows the VM's own settings; the Run Once ones are only in the
    payload."""
    vm = fx.vm_data('runonce')
    assert vm.run_once
    meta, _, _, _ = cloudinit.render(vm)
    assert meta['hostname'] == 'before-runonce'
    assert fx.iso_json('runonce', 'latest/meta_data.json')['hostname'] == (
        'after-runonce'
    )


# The datasource lock and other textual cleaning.


@pytest.mark.parametrize('scenario', fx.PLAIN + ('runonce',))
def test_strip_datasource_lock_on_engine_user_data(scenario):
    user_data = fx.iso_file(scenario, 'latest/user_data')
    if not cloudinit.is_cloud_config(user_data):
        assert cloudinit.strip_datasource_lock(user_data) == user_data
        return
    stripped = cloudinit.strip_datasource_lock(user_data)
    assert 'NoCloud' not in stripped
    expected = yaml.safe_load(user_data)
    actual = yaml.safe_load(stripped)
    # yaml keeps the last runcmd: the custom script's one, if any.
    runcmd = expected.pop('runcmd')
    if any('datasource_list' in str(item) for item in runcmd):
        assert 'runcmd' not in actual
    else:
        assert actual.pop('runcmd') == runcmd
    actual.pop('runcmd', None)
    assert actual == expected


def test_strip_datasource_lock_keeps_custom_runcmd():
    stripped = cloudinit.strip_datasource_lock(
        fx.iso_file('full', 'latest/user_data')
    )
    assert yaml.safe_load(stripped)['runcmd'] == ['touch /tmp/custom-runcmd']
    assert stripped.count('runcmd:') == 1


def test_strip_datasource_lock_keeps_other_items():
    user_data = (
        '#cloud-config\n'
        'runcmd:\n'
        '  - echo one\n'
        '  - "sed -i x; echo \'datasource_list: [NoCloud, ConfigDrive]\'"\n'
        '  - - echo\n'
        '    - two\n'
        'timezone: UTC\n'
    )
    stripped = cloudinit.strip_datasource_lock(user_data)
    assert yaml.safe_load(stripped) == {
        'runcmd': ['echo one', ['echo', 'two']],
        'timezone': 'UTC',
    }


def test_strip_datasource_lock_without_lock_is_identity():
    user_data = '#cloud-config\nruncmd:\n- echo hi\n'
    assert cloudinit.strip_datasource_lock(user_data) == user_data


def test_strip_top_level_key_removes_every_entry():
    user_data = (
        '#cloud-config\npassword: a\nuser: u\nchpasswd:\n  expire: false\n'
        'password: |\n  b\n  c\n'
    )
    stripped = cloudinit.strip_top_level_key(user_data, 'password')
    assert yaml.safe_load(stripped) == {
        'user': 'u',
        'chpasswd': {'expire': False},
    }


def test_top_level_value_takes_last():
    user_data = '#cloud-config\npassword: a\nuser: u\npassword: b\n'
    assert cloudinit.top_level_value(user_data, 'password') == 'b'
    assert cloudinit.top_level_value(user_data, 'timezone') is None
    assert cloudinit.top_level_value('not yaml', 'password') is None


def test_cloud_config_empty():
    assert cloudinit.cloud_config({}) is None
    assert cloudinit.cloud_config({}, 'runcmd: []\n').startswith(
        '#cloud-config\n'
    )


# Network data.


def test_network_data_skips_nics_not_on_boot():
    vm = make_vm(
        nic_configurations=[
            nic('eth0', boot_protocol='dhcp', on_boot=False),
            nic('eth1', boot_protocol='dhcp'),
        ]
    )
    data = cloudinit.openstack_network_data(vm)
    assert [link['id'] for link in data['links']] == ['eth1']


def test_network_data_ipv6_and_unsupported():
    vm = make_vm(
        dns_servers='1.1.1.1',
        nic_configurations=[
            nic(
                'eth0',
                boot_protocol='autoconf',
                ipv6_boot_protocol='static',
                ipv6_address='2001:db8::5',
                ipv6_prefix=64,
                ipv6_gateway='2001:db8::1',
            ),
            nic('eth1', boot_protocol='static'),
        ],
    )
    data = cloudinit.openstack_network_data(vm)
    assert data['networks'] == [
        {
            'id': 'eth0',
            'link': 'eth0',
            'type': 'ipv6',
            'ip_address': '2001:db8::5',
            'netmask': '64',
            'gateway': '2001:db8::1',
            'dns_nameservers': ['1.1.1.1'],
        }
    ]
    assert data['services'] == [{'type': 'dns', 'address': '1.1.1.1'}]


def test_network_data_empty():
    assert cloudinit.openstack_network_data(make_vm()) == {}
    _, _, network_data, _ = cloudinit.render(make_vm())
    assert network_data is None


# Ignition.


def test_ignition_adds_version_hostname_and_user():
    vm = make_vm(
        hostname='h', user_name='core', ssh_keys=['k1'], is_ignition=True
    )
    data = json.loads(ignition.render(vm, 'hash', '2.3.0'))
    assert data['ignition'] == {'version': '2.3.0'}
    assert data['storage']['files'][0]['contents'] == {'source': 'data:,h'}
    assert data['passwd']['users'] == [
        {'name': 'core', 'passwordHash': 'hash', 'sshAuthorizedKeys': ['k1']}
    ]


def test_ignition_keeps_existing_user_and_hostname():
    script = json.dumps(
        {
            'ignition': {'version': '3.1.0'},
            'passwd': {'users': [{'name': 'core'}], 'groups': []},
            'storage': {'files': [{'path': '/etc/hostname'}]},
        }
    )
    vm = make_vm(user_name='core', custom_script=script, is_ignition=True)
    data = json.loads(ignition.render(vm, 'hash'))
    assert data['passwd'] == {'users': [{'name': 'core'}], 'groups': []}
    assert data['storage']['files'] == [{'path': '/etc/hostname'}]
    assert data['ignition']['version'] == '3.1.0'


def test_ignition_without_password():
    vm = make_vm(user_name='core', is_ignition=True)
    users = json.loads(ignition.render(vm))['passwd']['users']
    assert users == [{'name': 'core'}]


@pytest.mark.parametrize('script', ['not json', '[1]'])
def test_ignition_invalid_script(script):
    with pytest.raises(RenderError):
        ignition.render(make_vm(custom_script=script, is_ignition=True))


def test_ignition_password_helpers():
    user_data = fx.iso_file('ignition', 'latest/user_data')
    assert ignition.password_of(user_data) == 'secret'
    assert ignition.password_of(user_data, 'core') is None
    stripped = ignition.strip_password(user_data, 'core2')
    assert 'passwordHash' not in stripped
    assert ignition.password_of(stripped) is None
    assert ignition.strip_password(user_data, 'core') == user_data
    assert ignition.strip_password('#cloud-config\n') == '#cloud-config\n'


def test_is_ignition():
    assert model.is_ignition('rhcos_x64', None)
    assert not model.is_ignition('other_linux', None)
    assert model.is_ignition('other_linux', '{"ignition": {}}')
    assert not model.is_ignition('other_linux', '{"a": 1}')
    assert not model.is_ignition('other_linux', '{bad')


# OpenStack and EC2 documents.


def test_openstack_versions_by_date():
    early = openstack.versions(datetime.date(2013, 1, 1))
    assert early == ['2012-08-10', 'latest']
    today = openstack.versions(datetime.date(2100, 1, 1))
    assert today == list(constants.OPENSTACK_VERSIONS) + ['latest']
    assert not openstack.is_version('2025-04-04', datetime.date(2020, 1, 1))


def test_openstack_meta_data():
    vm = make_vm(
        name='vm-name',
        cluster_name='Cluster',
        datacenter_name='DC',
        datacenter_id='dc-id',
    )
    ci_meta, _, _, _ = cloudinit.render(fx.vm_data('full'))
    md = openstack.meta_data(ci_meta, 'uuid-1', vm, 'cluster')
    assert md['uuid'] == 'uuid-1'
    assert md['name'] == 'vm-name'
    assert md['hostname'] == 'full-vm'
    assert md['launch_index'] == 0
    assert md['availability_zone'] == 'Cluster'
    assert md['project_id'] == 'dc-id'
    assert sorted(md['public_keys']) == ['key-0', 'key-1']
    assert md['keys'][1]['data'].startswith('ssh-rsa ')

    def zone(vm_data, mode):
        md = openstack.meta_data(ci_meta, 'u', vm_data, mode)
        return md['availability_zone']

    assert zone(vm, 'datacenter') == 'DC'
    assert zone(None, 'cluster') == 'nova'
    assert zone(vm, 'zone-a') == 'zone-a'


def test_openstack_meta_data_keeps_network_config():
    ci_meta = fx.iso_json('static-eni', 'latest/meta_data.json')
    md = openstack.meta_data(ci_meta, 'u')
    assert md['network_config']['content_path'] == '/content/0000'


def test_random_seed():
    md = openstack.with_random_seed({'uuid': 'u'})
    assert len(base64.b64decode(md['random_seed'])) == 512
    assert openstack.with_random_seed(md)['random_seed'] != md['random_seed']


def ec2_tree():
    ci_meta, _, _, _ = cloudinit.render(fx.vm_data('full'))
    md = openstack.meta_data(
        ci_meta, VM_ID, make_vm(template_id='tpl'), 'zone'
    )
    return ec2.tree(md, make_vm(template_id='tpl'), '10.0.0.5')


def test_ec2_tree():
    tree = ec2_tree()
    assert tree['instance-id'] == VM_ID
    assert tree['ami-id'] == 'tpl'
    assert tree['local-ipv4'] == '10.0.0.5'
    assert tree['local-hostname'] == 'full-vm'
    assert tree['reservation-id'] == 'r-74511157'


def test_ec2_listings():
    tree = ec2_tree()
    root = ec2.lookup(tree, []).split('\n')
    assert 'placement/' in root and 'public-keys/' in root
    assert 'instance-id' in root
    assert ec2.lookup(tree, ['public-keys']) == '0=key-0\n1=key-1'
    assert ec2.lookup(tree, ['public-keys', '0']) == 'openssh-key'
    assert ec2.lookup(tree, ['public-keys', '1', 'openssh-key']).startswith(
        'ssh-rsa '
    )
    assert ec2.lookup(tree, ['placement', 'availability-zone']) == 'zone'
    assert ec2.lookup(tree, ['instance-id'], directory=True) is None
    assert ec2.lookup(tree, ['nothing']) is None
    assert ec2.lookup(tree, ['instance-id', 'x']) is None


def test_ec2_versions():
    assert ec2.versions()[-1] == 'latest'
    assert ec2.is_version('2009-04-04')
    assert not ec2.is_version('2030-01-01')
