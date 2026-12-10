"""The Duet password must not reach the console, the journal or a log file."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

import meltingplot.duet_simplyprint_connector.__main__ as main_module
import meltingplot.duet_simplyprint_connector.cli.autodiscover as autodiscover_module
from meltingplot.duet_simplyprint_connector.duet.base import REDACTED, password_redacted

from .context import DuetSoftwareFramework, RepRapFirmware

PASSWORD = 's3cret-pw'


def _response_error(url, error_type=aiohttp.ClientResponseError, status=503):
    url = URL(url)
    request_info = aiohttp.RequestInfo(
        url=url,
        method='GET',
        headers=CIMultiDictProxy(CIMultiDict()),
        real_url=url,
    )
    return error_type(request_info, (), status=status, message='Service Unavailable')


def test_password_redacted_strips_password_from_error_url():
    with pytest.raises(aiohttp.ClientResponseError) as excinfo:
        with password_redacted():
            raise _response_error(f'http://10.42.0.2/rr_connect?password={PASSWORD}&sessionKey=yes')

    error = excinfo.value
    assert PASSWORD not in str(error)
    assert PASSWORD not in repr(error.request_info)
    assert error.request_info.url.query['password'] == REDACTED
    assert error.request_info.real_url.query['password'] == REDACTED
    assert error.request_info.url.query['sessionKey'] == 'yes'
    assert error.status == 503
    assert error.message == 'Service Unavailable'
    # The original error, which still carries the password, is not chained.
    assert error.__suppress_context__ is True
    assert error.__cause__ is None


def test_password_redacted_keeps_the_error_type():
    with pytest.raises(aiohttp.ContentTypeError) as excinfo:
        with password_redacted():
            raise _response_error(
                f'http://10.42.0.2/machine/connect?password={PASSWORD}',
                error_type=aiohttp.ContentTypeError,
                status=200,
            )

    assert PASSWORD not in str(excinfo.value)


def test_password_redacted_leaves_other_urls_alone():
    original = _response_error('http://10.42.0.2/rr_model?key=state')

    with pytest.raises(aiohttp.ClientResponseError) as excinfo:
        with password_redacted():
            raise original

    assert str(excinfo.value.request_info.url) == 'http://10.42.0.2/rr_model?key=state'


def test_password_redacted_passes_other_errors_through():
    with pytest.raises(aiohttp.ServerDisconnectedError):
        with password_redacted():
            raise aiohttp.ServerDisconnectedError()


def _session_failing_with(error):
    session = AsyncMock(aiohttp.ClientSession)
    session.get.return_value.__aenter__.side_effect = error
    session.closed = False
    session.headers = {}
    return session


@pytest.mark.asyncio
async def test_rrf_connect_error_does_not_show_password():
    error = _response_error(f'http://10.42.0.2/rr_connect?password={PASSWORD}&sessionKey=yes')
    api = RepRapFirmware(session=_session_failing_with(error), password=PASSWORD)

    with pytest.raises(aiohttp.ClientResponseError) as excinfo:
        await api.connect()

    assert PASSWORD not in str(excinfo.value)
    assert excinfo.value.status == 503


@pytest.mark.asyncio
async def test_dsf_connect_error_does_not_show_password():
    error = _response_error(f'http://10.42.0.2/machine/connect?password={PASSWORD}')
    api = DuetSoftwareFramework(session=_session_failing_with(error), password=PASSWORD)

    with pytest.raises(aiohttp.ClientResponseError) as excinfo:
        await api.connect()

    assert PASSWORD not in str(excinfo.value)
    assert excinfo.value.status == 503


@pytest.mark.parametrize('api_type', [RepRapFirmware, DuetSoftwareFramework])
def test_api_repr_does_not_show_password(api_type):
    api = api_type(password=PASSWORD)

    assert PASSWORD not in repr(api)


def test_autodiscover_does_not_echo_password(monkeypatch, capsys):
    monkeypatch.setattr(
        autodiscover_module,
        'get_local_ip_and_mac',
        lambda: SimpleNamespace(ip='192.168.1.10', mac='00:00:00:00:00:00'),
    )
    connect_to_range = AsyncMock(return_value=[])
    monkeypatch.setattr(autodiscover_module, 'connect_to_range', connect_to_range)
    app = MagicMock()
    app.config_manager.get_all.return_value = []

    discovery = autodiscover_module.AutoDiscover(app)
    discovery._autodiscover(password=PASSWORD, ipv4_range='127.0.0.1/32', ipv6_range='::1/128')

    out = capsys.readouterr().out
    assert 'Starting autodiscovery' in out
    assert PASSWORD not in out
    assert connect_to_range.await_args.args[0] == PASSWORD


def test_network_rescan_does_not_echo_password(monkeypatch, capsys):
    monkeypatch.setattr(
        main_module,
        'rescan_existing_networks',
        lambda app: {'192.168.1.0/24': PASSWORD, 'fd00::/120': PASSWORD},
    )
    autodiscover = MagicMock()

    main_module.run_app(autodiscover, MagicMock(), False, MagicMock())

    out = capsys.readouterr().out
    assert 'Scanning existing network: 192.168.1.0/24' in out
    assert PASSWORD not in out
    assert 'password' not in out  # not even masked
    assert autodiscover._autodiscover.call_count == 2
    assert all(c.kwargs['password'] == PASSWORD for c in autodiscover._autodiscover.call_args_list)
