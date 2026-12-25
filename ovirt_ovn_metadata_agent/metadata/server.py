"""HTTP server on the agent's unix socket; haproxy is its only client.

Each request carries X-oVirt-Network-ID, X-oVirt-IP and X-oVirt-Metadata-Key
set by haproxy. The key must be the one of the network, then the client is
resolved to its VM port and the path is answered by api.MetadataApi.

Neither the key nor response bodies are logged.
"""

import http.server
import logging
import socketserver
import time

from .. import constants
from .. import utils

LOG = logging.getLogger(__name__)

NETWORK_HEADER = constants.HEADER_NETWORK_ID
IP_HEADER = constants.HEADER_IP
KEY_HEADER = constants.HEADER_KEY


class MetadataServer(
    socketserver.ThreadingMixIn, socketserver.UnixStreamServer
):
    daemon_threads = True

    def __init__(self, path, keystore, resolver, api, group=None):
        self.keystore = keystore
        self.resolver = resolver
        self.api = api
        utils.remove_file(path)
        super().__init__(path, MetadataHandler)
        utils.set_owner(path, constants.SOCKET_MODE, group)


class MetadataHandler(http.server.BaseHTTPRequestHandler):
    server_version = 'ovirt-ovn-metadata-agent'
    protocol_version = 'HTTP/1.0'

    def address_string(self):
        """client_address of a unix socket is empty: name the client IP
        that haproxy reported, if the headers are parsed already."""
        headers = getattr(self, 'headers', None)
        return (headers.get(IP_HEADER) if headers else None) or 'haproxy'

    def log_message(self, format, *args):  # pylint: disable=redefined-builtin
        LOG.debug(format, *args)

    def log_request(self, code='-', size='-'):
        """Requests are logged by _serve()."""

    def _allowed_methods(self):
        if self.server.api.accepts_put():
            return ('GET', 'HEAD', 'PUT')
        return ('GET', 'HEAD')

    def _reply(self, code, body=None, content_type='text/plain', headers=None):
        if body is None:
            body = '%d %s\n' % (code, self.responses.get(code, ('',))[0])
        data = body if isinstance(body, bytes) else body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        if code == 405:
            self.send_header('Allow', ', '.join(self._allowed_methods()))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(data)
        return code

    def _serve(self):
        started = time.monotonic()
        network_id = self.headers.get(NETWORK_HEADER)
        ip = self.headers.get(IP_HEADER)
        mac = None
        try:
            code, mac = self._handle(network_id, ip)
        except Exception:  # pylint: disable=broad-except
            LOG.exception('Request %s failed', self.path)
            code = self._reply(500)
        LOG.info(
            'network=%s ip=%s mac=%s method=%s path=%s status=%s '
            'time=%.3fs',
            network_id,
            ip,
            mac,
            self.command,
            self.path,
            code,
            time.monotonic() - started,
        )

    do_GET = _serve  # noqa: N815
    do_HEAD = _serve  # noqa: N815
    do_POST = _serve  # noqa: N815
    do_PUT = _serve  # noqa: N815
    do_DELETE = _serve  # noqa: N815
    do_PATCH = _serve  # noqa: N815
    do_OPTIONS = _serve  # noqa: N815

    def _handle(self, network_id, ip):
        key = self.headers.get(KEY_HEADER)
        if not network_id or not ip or not key:
            return self._reply(400), None
        if not self.server.keystore.check(network_id, key):
            LOG.warning(
                'Rejected request for network %s from %s: wrong key or '
                'unknown network',
                network_id,
                ip,
            )
            return self._reply(403), None
        # The body first: a reply before it is read may reset the
        # connection while the client still sends it.
        if not self._drop_body():
            return self._reply(413), None
        if self.command not in self._allowed_methods():
            return self._reply(405), None
        identity = self.server.resolver.resolve(network_id, ip)
        if identity is None:
            return self._reply(404), None
        headers = dict((k.lower(), v) for k, v in self.headers.items())
        response = self.server.api.handle(
            self.path, identity, self.command, headers
        )
        return (
            self._reply(
                response.status,
                response.body,
                response.content_type,
                response.headers,
            ),
            identity.mac,
        )

    def _drop_body(self):
        """Read and drop a request body (a PUT may send one); False if it
        is too large or its length is invalid."""
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            return False
        if length < 0 or length > constants.MAX_REQUEST_BODY:
            return False
        if length:
            self.rfile.read(length)
        return True
