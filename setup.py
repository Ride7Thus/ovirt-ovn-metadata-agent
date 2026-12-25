"""Install script; plain setuptools so that el8 (setuptools 39) can build
it."""

import re

from setuptools import find_packages
from setuptools import setup


def version():
    with open('ovirt_ovn_metadata_agent/__init__.py') as f:
        return re.search(r"__version__ = '([^']+)'", f.read()).group(1)


setup(
    name='ovirt-ovn-metadata-agent',
    version=version(),
    description='OpenStack/EC2 metadata service for oVirt VMs on OVN networks',
    license='GPLv2+',
    packages=find_packages(exclude=['tests', 'tests.*']),
    package_data={'ovirt_ovn_metadata_agent': ['templates/*.j2']},
    python_requires='>=3.6',
    install_requires=[
        'ovsdbapp',
        'ovirt-engine-sdk-python',
        'pyroute2',
        'pycdlib',
        'PyYAML',
        'Jinja2',
    ],
    entry_points={
        'console_scripts': [
            'ovirt-ovn-metadata-agent='
            'ovirt_ovn_metadata_agent.__main__:main',
        ],
    },
)
