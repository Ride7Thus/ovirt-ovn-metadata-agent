"""Metadata paths of OpenStack and EC2.

MetadataApi.handle() maps a request (method, path, headers) of an
identified client to a Response. The VM is looked up only for paths that
need its data, so version listings work while the engine is down.
user_data, vendor data and tokens are never logged.

IMDSv2 ([METADATA] imdsv2) covers the EC2 paths only: PUT
/latest/api/token issues a token, a GET with a token is checked, and with
"required" a GET without one is refused. The OpenStack paths stay open:
cloud-init's OpenStack datasource sends no token.
"""

import collections
import datetime
import json
import logging

from .. import constants as c
from ..datasource.merge import Unavailable
from ..datasource.merge import build_vm_view
from ..engine.client import EngineError
from ..render import RenderError
from ..render import ec2
from ..render import openstack
from ..render.template import UserDataTemplate
from ..vendordata import named_parts
from ..vendordata.dynamic import DynamicVendorData
from ..vendordata.static import StaticVendorData
from . import imds
from .ec2_providers import Ec2Providers

LOG = logging.getLogger(__name__)

Response = collections.namedtuple(
    'Response', 'status body content_type headers'
)
Response.__new__.__defaults__ = (None,)

TOKEN_HEADER = c.IMDS_TOKEN_HEADER.lower()
TTL_HEADER = c.IMDS_TTL_HEADER.lower()
FORWARDED_FOR = c.FORWARDED_FOR_HEADER.lower()

TEXT = 'text/plain; charset=utf-8'
JSON = 'application/json'
DEBUG_IDENTITY_PATH = c.DEBUG_IDENTITY_PATH


def text(body, status=200):
    return Response(status, body, TEXT)


def as_json(obj, status=200):
    return Response(status, json.dumps(obj, sort_keys=True), JSON)


def error(status):
    return Response(status, None, TEXT)


class MetadataApi(object):
    def __init__(
        self,
        cfg,
        locator,
        rest_source,
        payload_store,
        vmstate,
        debug=False,
        today=datetime.date.today,
        tokens=None,
        static_vendor=None,
        dynamic_vendor=None,
        ec2_providers=None,
    ):
        self.cfg = cfg
        self.locator = locator
        self.rest_source = rest_source
        self.payload_store = payload_store
        self.vmstate = vmstate
        self.debug = debug
        self.today = today
        self.tokens = tokens or imds.Tokens()
        self.static_vendor = static_vendor or StaticVendorData(
            cfg.vendordata.static_dir, cfg.vendordata.package_static_dir
        )
        if dynamic_vendor is None:
            dynamic_vendor = DynamicVendorData(
                cfg.vendordata.dynamic_targets,
                timeout=cfg.vendordata.dynamic_timeout,
                ca_file=cfg.vendordata.dynamic_ca_file,
                cache_ttl=cfg.engine.cache_ttl,
                directories=(
                    cfg.vendordata.package_targets_dir,
                    cfg.vendordata.targets_dir,
                ),
            )
        self.dynamic_vendor = dynamic_vendor
        self.ec2_providers = ec2_providers or Ec2Providers(
            (
                cfg.metadata.package_ec2_providers_dir,
                cfg.metadata.ec2_providers_dir,
            ),
            ca_file=cfg.vendordata.dynamic_ca_file,
        )
        path = cfg.metadata.user_data_template
        self.template = UserDataTemplate(path) if path else None

    def accepts_put(self):
        """PUT is a method of the API (for IMDSv2 tokens)."""
        return (
            self.cfg.metadata.enable_ec2 and self.cfg.metadata.imdsv2 != 'off'
        )

    def handle(self, path, identity, method='GET', headers=None):
        """Response for a request from identity (identity.Identity);
        headers: {lower-case name: value}."""
        path = path.split('?', 1)[0]
        parts = [p for p in path.split('/') if p]
        try:
            return self._route(method, path, parts, identity, headers or {})
        except Unavailable as e:
            LOG.warning('%s', e)
            return error(503)
        except EngineError as e:
            LOG.warning('Engine: %s', e)
            return error(503)
        except RenderError as e:
            LOG.error('%s', e)
            return error(500)

    def _route(self, method, path, parts, identity, headers):
        if method == 'PUT':
            return self._put(parts, identity, headers)
        if self.debug and path == DEBUG_IDENTITY_PATH:
            return as_json(identity._asdict())
        if parts and parts[0] == 'openstack':
            if not self.cfg.metadata.enable_openstack:
                return error(404)
            return self._openstack(parts[1:], identity)
        if not self.cfg.metadata.enable_ec2:
            return error(404)
        denied = self._check_token(identity, headers)
        if denied is not None:
            return denied
        return self._ec2(path, parts, identity)

    # IMDSv2.

    def _put(self, parts, identity, headers):
        if not self.accepts_put() or tuple(parts) != c.IMDS_TOKEN_PATH:
            return error(405)
        if FORWARDED_FOR in headers:
            # As AWS: a token request relayed by a proxy is refused.
            LOG.warning(
                'IMDSv2 token request from %s with %s refused',
                identity.ip,
                c.FORWARDED_FOR_HEADER,
            )
            return error(403)
        try:
            ttl = imds.parse_ttl(headers.get(TTL_HEADER))
        except imds.BadTtl as e:
            LOG.info('IMDSv2 token request from %s: TTL %s', identity.ip, e)
            return error(400)
        vm_id = self._vm_id(identity)
        if vm_id is None:
            return error(404)
        return Response(
            200,
            self.tokens.issue(vm_id, ttl),
            TEXT,
            {c.IMDS_TTL_HEADER: str(ttl)},
        )

    def _check_token(self, identity, headers):
        """None if the request may go on, else the error Response."""
        mode = self.cfg.metadata.imdsv2
        if mode == 'off':
            return None
        token = headers.get(TOKEN_HEADER)
        if token is None:
            return error(401) if mode == 'required' else None
        vm_id = self._vm_id(identity)
        if vm_id is None or not self.tokens.valid(token, vm_id):
            LOG.info('IMDSv2: invalid or expired token from %s', identity.ip)
            return error(401)
        return None

    # VM data.

    def _vm_id(self, identity):
        return self.locator.vm_id_by_mac(identity.mac, identity.vnic_id)

    def _view(self, identity):
        vm_id = self._vm_id(identity)
        if vm_id is None:
            return None
        return build_vm_view(
            vm_id,
            self.rest_source,
            self.payload_store,
            self.vmstate,
            self.cfg,
            self.template,
        )

    def _vendor_data(self, name, identity):
        """vendor_data.json: the static data; vendor_data2.json: {"static":
        the static data, <target>: its answer, "cloud-init": the
        "cloud-init" parts of the answers in target name order, named
        <target>-<n> (vendordata.named_part)}, keys without data left
        out. The VM is looked up only when data depends on it."""
        dynamic = (
            name == 'vendor_data2.json' and self.dynamic_vendor.has_targets()
        )
        view = None
        if dynamic or self.static_vendor.needs_placement():
            view = self._view(identity)
            if view is None:
                return error(404)
        vm = view.vm if view is not None else None
        static = self.static_vendor.load(
            vm.datacenter_name if vm else None,
            vm.cluster_name if vm else None,
        )
        if name == 'vendor_data.json':
            return as_json(static)
        result = {}
        if static:
            result[c.VENDOR_DATA_STATIC_KEY] = static
        if dynamic:
            md = view.meta_data
            answers = self.dynamic_vendor.load(view.vm_id, md, vm)
            result.update(answers)
            parts = []
            for target in sorted(answers):
                parts += named_parts(
                    target, answers[target].get(c.VENDOR_DATA_CLOUD_INIT_KEY)
                )
            if parts:
                result[c.VENDOR_DATA_CLOUD_INIT_KEY] = parts
        return as_json(result)

    def _user_data(self, view, identity):
        if view.user_data_error is not None:
            raise view.user_data_error
        if view.user_data is None:
            return None
        if (
            self.cfg.metadata.require_port_security
            and not identity.port_security
        ):
            LOG.info(
                'Port %s has no port security: user_data withheld',
                identity.logical_port,
            )
            return None
        return view.user_data

    def _openstack(self, parts, identity):
        if not parts:
            return text('\n'.join(openstack.versions(self.today())))
        if parts[0] == 'content' and len(parts) == 2:
            view = self._view(identity)
            if view is None:
                return error(404)
            data = view.extra_files.get('content/' + parts[1])
            if data is None:
                return error(404)
            return Response(200, data, TEXT)
        if not openstack.is_version(parts[0], self.today()):
            return error(404)
        if len(parts) == 1:
            return text('\n'.join(openstack.FILES))
        if len(parts) != 2:
            return error(404)
        name = parts[1]
        if name in ('vendor_data.json', 'vendor_data2.json'):
            return self._vendor_data(name, identity)
        if name not in ('meta_data.json', 'user_data', 'network_data.json'):
            return error(404)
        view = self._view(identity)
        if view is None:
            return error(404)
        if name == 'meta_data.json':
            return as_json(openstack.with_random_seed(view.meta_data))
        if name == 'network_data.json':
            if not view.network_data:
                return error(404)
            return as_json(view.network_data)
        user_data = self._user_data(view, identity)
        if user_data is None:
            return error(404)
        return text(user_data)

    def _ec2(self, path, parts, identity):
        if not parts:
            return text('\n'.join(ec2.versions()))
        if not ec2.is_version(parts[0]):
            return error(404)
        if len(parts) == 1:
            return text('meta-data/\nuser-data')
        if parts[1] == 'user-data' and len(parts) == 2:
            view = self._view(identity)
            if view is None:
                return error(404)
            user_data = self._user_data(view, identity)
            if user_data is None:
                return error(404)
            return text(user_data)
        if parts[1] != 'meta-data':
            return error(404)
        view = self._view(identity)
        if view is None:
            return error(404)
        tags = None
        if self.cfg.metadata.ec2_instance_tags:
            tags = ec2.instance_tags(
                openstack.vm_meta(view.vm, self.cfg.metadata.meta_sources)
            )
        tree = ec2.tree(
            view.meta_data, view.vm, identity.ip, version=parts[0], tags=tags
        )
        if parts[0] == ec2.LATEST:
            tree = self.ec2_providers.apply(
                tree, parts[2:], view, self.cfg.metadata.ec2_instance_tags
            )
        body = ec2.lookup(tree, parts[2:], directory=path.endswith('/'))
        if body is None:
            return error(404)
        return text(body)
