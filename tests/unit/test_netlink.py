"""The pyroute2 version differences handled by network.netlink; the real
kernel calls are covered by tests/functional."""

import errno
from unittest import mock

import pytest
from pyroute2 import NetlinkError
from pyroute2.netlink import NLM_F_ACK
from pyroute2.netlink import NLM_F_REQUEST
from pyroute2.netlink.rtnl import RTM_DELLINK

from ovirt_ovn_metadata_agent.network import netlink


def test_open_host_namespace():
    iproute = mock.Mock()
    assert netlink.open_iproute(None, iproute) is iproute.return_value
    iproute.assert_called_once_with()


def test_open_netns_pyroute2_07():
    iproute = mock.Mock()
    assert netlink.open_iproute('ns1', iproute) is iproute.return_value
    iproute.assert_called_once_with(netns='ns1', flags=0)


def test_open_netns_pyroute2_06():
    """No netns argument: the socket is opened in a thread inside ns."""
    calls = []

    def iproute(**kwargs):
        if kwargs:
            raise TypeError('unexpected keyword argument netns')
        calls.append('opened')
        return 'ipr'

    with mock.patch.object(
        netlink, 'run_in_netns', side_effect=lambda ns, fn: (ns, fn())
    ):
        assert netlink.open_iproute('ns1', iproute) == ('ns1', 'ipr')
    assert calls == ['opened']


def test_delete():
    request = mock.Mock(return_value='ok')
    assert netlink.delete(request, RTM_DELLINK, index=3) == 'ok'
    request.assert_called_once_with('del', index=3)


def test_delete_repeated_with_plain_flags():
    request = mock.Mock(
        side_effect=[NetlinkError(errno.EOPNOTSUPP, 'bulk'), 'ok']
    )
    assert netlink.delete(request, RTM_DELLINK, index=3) == 'ok'
    assert request.call_args_list == [
        mock.call('del', index=3),
        mock.call((RTM_DELLINK, NLM_F_REQUEST | NLM_F_ACK), index=3),
    ]


def test_delete_other_errors():
    request = mock.Mock(side_effect=NetlinkError(errno.ENODEV, 'gone'))
    with pytest.raises(NetlinkError):
        netlink.delete(request, RTM_DELLINK, index=3)
    assert request.call_count == 1


def test_run_in_netns_uses_a_thread(monkeypatch):
    entered = []
    monkeypatch.setattr(netlink, '_enter', entered.append)
    assert netlink.run_in_netns('ns1', lambda: 42) == 42
    assert entered == ['ns1']

    def fail():
        raise OSError(errno.ENOENT, 'no netns')

    with pytest.raises(OSError):
        netlink.run_in_netns('ns1', fail)


def test_wait_for():
    values = iter([None, 0, 'mac'])
    assert netlink.wait_for(lambda: next(values), 5, interval=0) == 'mac'
    assert netlink.wait_for(lambda: None, 0, interval=0) is None
