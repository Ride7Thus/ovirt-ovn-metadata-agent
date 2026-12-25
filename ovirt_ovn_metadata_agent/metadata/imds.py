"""IMDSv2 session tokens ([METADATA] imdsv2).

A token is base64url("<vm_id>|<expires>|<hmac>"), hmac = HMAC-SHA256 of
"<vm_id>|<expires>" with a secret made at agent start: tokens are bound to
one VM and die with the agent (a client then asks for a new one, as after
an expiry).
"""

import base64
import binascii
import hashlib
import hmac
import secrets
import time

from .. import constants as c

TTL_MIN = c.IMDS_TTL_MIN
TTL_MAX = c.IMDS_TTL_MAX


class BadTtl(ValueError):
    """The TTL header is missing or out of range."""


def parse_ttl(value):
    """Seconds of the X-aws-ec2-metadata-token-ttl-seconds header; raises
    BadTtl."""
    try:
        ttl = int((value or '').strip())
    except ValueError:
        raise BadTtl('not an integer')
    if not TTL_MIN <= ttl <= TTL_MAX:
        raise BadTtl('out of range')
    return ttl


class Tokens(object):
    def __init__(self, secret=None, clock=time.time):
        self._secret = secret or secrets.token_bytes(c.IMDS_SECRET_BYTES)
        self._clock = clock

    def _mac(self, payload):
        return hmac.new(
            self._secret, payload.encode('utf-8'), hashlib.sha256
        ).hexdigest()

    def issue(self, vm_id, ttl):
        expires = int(self._clock()) + ttl
        payload = '%s|%d' % (vm_id, expires)
        token = '%s|%s' % (payload, self._mac(payload))
        return base64.urlsafe_b64encode(token.encode('utf-8')).decode('ascii')

    def valid(self, token, vm_id):
        """True if token was issued to vm_id and has not expired."""
        try:
            raw = base64.urlsafe_b64decode(token.strip().encode('ascii'))
            token_vm, expires, mac = raw.decode('utf-8').split('|')
            expires = int(expires)
        except (ValueError, UnicodeError, binascii.Error):
            return False
        payload = '%s|%d' % (token_vm, expires)
        if not hmac.compare_digest(mac, self._mac(payload)):
            return False
        return token_vm == vm_id and self._clock() < expires
