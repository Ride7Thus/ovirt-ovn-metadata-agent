"""Helpers shared by the agent modules: running commands, atomic file
writes, logging setup.

Every external command (ip, ovs-vsctl, haproxy, arping) goes through run(),
so tests mock a single function.
"""

import grp
import logging
import os
import re
import subprocess
import sys
import tempfile
import uuid

LOG = logging.getLogger(__name__)

LOG_FORMAT = '%(levelname)s %(name)s: %(message)s'


class CommandError(Exception):
    def __init__(self, cmd, returncode, stderr):
        self.cmd = cmd
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(
            'Command %s failed (%s): %s'
            % (' '.join(cmd), returncode, (stderr or '').strip())
        )


_command_timeout = [30]


def set_command_timeout(seconds):
    """Default timeout of run(): [DEFAULT] command-timeout."""
    _command_timeout[0] = seconds


def run(cmd, check=True, timeout=None, pass_fds=(), env=None):
    """Run cmd (a list, no shell) and return its stdout. pass_fds: open
    files it inherits; env: variables added to its environment.

    With check=True a non-zero exit status raises CommandError carrying the
    command and its stderr. A timeout or a missing binary always raises
    CommandError. timeout None: the configured command timeout.
    """
    if timeout is None:
        timeout = _command_timeout[0]
    LOG.debug('Running %s', ' '.join(cmd))
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            universal_newlines=True,
            check=False,
            pass_fds=pass_fds,
            env=dict(os.environ, **env) if env else None,
        )
    except subprocess.TimeoutExpired:
        raise CommandError(cmd, None, 'timed out after %s s' % timeout)
    except OSError as e:
        raise CommandError(cmd, None, str(e))
    if check and proc.returncode != 0:
        raise CommandError(cmd, proc.returncode, proc.stderr)
    return proc.stdout


def atomic_write(path, data, mode, group=None):
    """Write data to path through a temporary file in the same directory
    and os.rename(); the file gets mode and, if given, the group (name)."""
    directory = os.path.dirname(path) or '.'
    fd, tmp = tempfile.mkstemp(
        dir=directory, prefix='.' + os.path.basename(path) + '.'
    )
    try:
        with os.fdopen(fd, 'w') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        if group is not None:
            gid = group_id(group)
            if gid is not None:
                os.chown(tmp, -1, gid)
        os.rename(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def group_id(name):
    """The gid of group name, None (with a warning) if there is none."""
    try:
        return grp.getgrnam(name).gr_gid
    except KeyError:
        LOG.warning('Group %s does not exist', name)
        return None


def remove_file(path):
    """Remove path if it exists."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def set_owner(path, mode, group=None):
    """chmod path and, if group is given and exists, chown it root:group."""
    os.chmod(path, mode)
    if group is not None:
        gid = group_id(group)
        if gid is not None:
            os.chown(path, 0, gid)


def ensure_dir(path, mode, group=None):
    """Create path if missing and set its mode and group."""
    os.makedirs(path, exist_ok=True)
    os.chmod(path, mode)
    if group is not None:
        gid = group_id(group)
        if gid is not None:
            os.chown(path, 0, gid)


_UUID_RE = re.compile(
    r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
)


def is_network_id(value):
    """True for a lower-case UUID string: the only form a network id takes.

    Network ids become file and namespace names, so anything else read from
    OVN or the file system is ignored.
    """
    if not isinstance(value, str) or not _UUID_RE.match(value):
        return False
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


# VM ids take the same form and become directory names too.
is_uuid = is_network_id


def setup_logging(level='INFO'):
    """Log to stderr (journald under systemd)."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    root = logging.getLogger()
    for old in list(root.handlers):
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(level)
    # Libraries that log every message they exchange at DEBUG level.
    for name in NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.INFO)


NOISY_LOGGERS = ('pyroute2',)
