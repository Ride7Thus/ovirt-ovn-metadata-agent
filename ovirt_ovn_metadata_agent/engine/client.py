"""oVirt Engine access through the Python SDK (ovirtsdk4) as a service
account.

The SDK logs in through the engine SSO (password grant), keeps the token,
gets a new one when a request gets 401, and serializes the requests of one
connection. This client adds repeats after network errors and 5xx answers,
maps SDK errors to EngineError/NotFound, and keeps a second connection with
a short timeout for queries that have a deadline (the vdsm hook waits 2 s).

Neither the password nor the token is logged: errors carry the operation
and the HTTP status only.
"""

import logging
import math
import threading
import time

import ovirtsdk4 as sdk

from .. import constants as c

LOG = logging.getLogger(__name__)

FIRST_RETRY_PAUSE = 0.5


def retry_pauses(retries):
    """Pauses before each repeat: 0.5, 1, 2, ... seconds."""
    return tuple(FIRST_RETRY_PAUSE * 2**i for i in range(retries))


class EngineError(Exception):
    """The engine can not be reached or answered with an error."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class NotFound(EngineError):
    """404: the object does not exist."""


def _describe(error):
    """An SDK error without anything secret: its class and HTTP code."""
    code = getattr(error, 'code', None)
    if code:
        return '%s (HTTP %s)' % (type(error).__name__, code)
    return type(error).__name__


def _is_transient(error):
    if isinstance(error, (sdk.ConnectionError, sdk.TimeoutError)):
        return True
    code = getattr(error, 'code', None)
    return code is None or code >= 500


class EngineClient(object):
    def __init__(
        self,
        url,
        ca_file,
        user,
        password_file,
        timeout=10,
        retries=3,
        connect=sdk.Connection,
        sleep=time.sleep,
    ):
        self.url = url.rstrip('/') + c.ENGINE_API_PATH.rstrip('/')
        self.ca_file = ca_file
        self.user = user
        self.password_file = password_file
        self.timeout = timeout
        self.retry_pauses = retry_pauses(retries)
        self._connect = connect
        self._sleep = sleep
        self._lock = threading.Lock()
        self._connection = None
        self._quick = None

    def _password(self):
        try:
            with open(self.password_file) as f:
                return f.read().rstrip('\r\n')
        except (IOError, OSError) as e:
            raise EngineError(
                'Can not read the engine password file %s: %s'
                % (self.password_file, e.strerror)
            )

    def connection(self):
        """The main SDK connection, created on first use."""
        with self._lock:
            if self._connection is None:
                self._connection = self._connect(
                    url=self.url,
                    username=self.user,
                    password=self._password(),
                    ca_file=self.ca_file,
                    timeout=self.timeout,
                )
            return self._connection

    def _reset(self):
        with self._lock:
            connections = (self._connection, self._quick)
            self._connection = self._quick = None
        for conn in connections:
            if conn is not None:
                try:
                    conn.close(logout=False)
                except Exception:  # pylint: disable=broad-except
                    LOG.debug('Closing an engine connection failed')

    def close(self):
        self._reset()

    def call(self, what, fn, retry=True):
        """fn(system_service) with repeats; what names the operation in
        errors. Raises NotFound or EngineError."""
        pauses = self.retry_pauses if retry else ()
        attempt = 0
        while True:
            try:
                return fn(self.connection().system_service())
            except sdk.NotFoundError:
                raise NotFound('%s: not found' % what, 404)
            except sdk.AuthError as e:
                self._reset()
                raise EngineError(
                    '%s: authentication as %s failed: %s'
                    % (what, self.user, _describe(e)),
                    getattr(e, 'code', None),
                )
            except sdk.Error as e:
                error = EngineError(
                    '%s: %s' % (what, _describe(e)), getattr(e, 'code', None)
                )
                if not _is_transient(e) or attempt >= len(pauses):
                    raise error
                if isinstance(e, sdk.ConnectionError):
                    self._reset()
            LOG.debug('%s; retrying', error)
            self._sleep(pauses[attempt])
            attempt += 1

    def call_quick(self, what, fn, budget):
        """fn(system_service) once, within budget seconds, on a connection
        sharing the main token. Raises EngineError (also when the budget is
        under the SDK's one second resolution)."""
        seconds = int(math.floor(budget))
        if seconds < 1:
            raise EngineError('%s: no time left' % what)
        try:
            token = self.connection().authenticate()
            with self._lock:
                if self._quick is None:
                    self._quick = self._connect(
                        url=self.url,
                        token=token,
                        ca_file=self.ca_file,
                        timeout=seconds,
                    )
                quick = self._quick
            return fn(quick.system_service())
        except sdk.NotFoundError:
            raise NotFound('%s: not found' % what, 404)
        except sdk.Error as e:
            with self._lock:
                self._quick = None
            raise EngineError(
                '%s: %s' % (what, _describe(e)), getattr(e, 'code', None)
            )

    # Queries.

    def vm(self, vm_id):
        """types.Vm with all content (initialization included)."""
        return self.call(
            'VM %s' % vm_id,
            lambda system: system.vms_service()
            .vm_service(vm_id)
            .get(all_content=True),
        )

    def vm_run_once(self, vm_id, budget):
        """run_once of the VM, read within budget seconds."""
        vm = self.call_quick(
            'VM %s' % vm_id,
            lambda system: system.vms_service().vm_service(vm_id).get(),
            budget,
        )
        return bool(vm.run_once)

    def vm_tags(self, vm_id):
        """Names of the tags of the VM."""
        tags = self.call(
            'tags of VM %s' % vm_id,
            lambda system: system.vms_service()
            .vm_service(vm_id)
            .tags_service()
            .list(),
        )
        return [tag.name for tag in tags if tag.name]

    def instance_type(self, instance_type_id):
        return self.call(
            'instance type %s' % instance_type_id,
            lambda system: system.instance_types_service()
            .instance_type_service(instance_type_id)
            .get(),
        )

    def search_vms(self, query):
        return self.call(
            'VM search',
            lambda system: system.vms_service().list(search=query),
        )

    def search_hosts(self, query):
        return self.call(
            'host search',
            lambda system: system.hosts_service().list(search=query),
        )

    def cluster(self, cluster_id):
        return self.call(
            'cluster %s' % cluster_id,
            lambda system: system.clusters_service()
            .cluster_service(cluster_id)
            .get(),
        )

    def datacenter(self, dc_id):
        return self.call(
            'data center %s' % dc_id,
            lambda system: system.data_centers_service()
            .data_center_service(dc_id)
            .get(),
        )
