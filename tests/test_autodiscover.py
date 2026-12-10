import pytest
from unittest.mock import AsyncMock, MagicMock
from meltingplot.duet_simplyprint_connector.cli.autodiscover import get_webcam_url, download_dwc_file
from meltingplot.duet_simplyprint_connector.duet.api import RepRapFirmware

import meltingplot.duet_simplyprint_connector.cli.autodiscover

@pytest.mark.asyncio
async def test_get_webcam_url_with_hostname():
    # Mock the RepRapFirmware instance
    duet = MagicMock(spec=RepRapFirmware)
    duet.address = "http://10.42.0.2"

    # Mock the download_dwc_file function
    async def mock_download_dwc_file(duet):
        return {
            "main": {
                "webcam": {
                    "url": "http://[HOSTNAME]:8081/0/stream?timestamp=1234567890"
                }
            }
        }

    # Replace the actual download_dwc_file with the mock
    global download_dwc_file
    original_download_dwc_file = download_dwc_file
    meltingplot.duet_simplyprint_connector.cli.autodiscover.download_dwc_file = mock_download_dwc_file
    #download_dwc_file = mock_download_dwc_file

    try:
        # Call the function
        result = await get_webcam_url(duet)

        # Assert the result
        assert result == "http://10.42.0.2:8081/0/stream?timestamp=1234567890"
    finally:
        # Restore the original function
        download_dwc_file = original_download_dwc_file

@pytest.mark.asyncio
async def test_get_webcam_url_with_ipv6():
    # Mock the RepRapFirmware instance
    duet = MagicMock(spec=RepRapFirmware)
    duet.address = "http://[::1]:8080"

    # Mock the download_dwc_file function
    async def mock_download_dwc_file(duet):
        return {
            "main": {
                "webcam": {
                    "url": "http://[::1]:8081/0/stream?timestamp=1234567890"
                }
            }
        }

    # Replace the actual download_dwc_file with the mock
    global download_dwc_file
    original_download_dwc_file = download_dwc_file
    meltingplot.duet_simplyprint_connector.cli.autodiscover.download_dwc_file = mock_download_dwc_file
    #download_dwc_file = mock_download_dwc_file

    try:
        # Call the function
        result = await get_webcam_url(duet)

        # Assert the result
        assert result == "http://[::1]:8081/0/stream?timestamp=1234567890"
    finally:
        # Restore the original function
        download_dwc_file = original_download_dwc_file

@pytest.mark.asyncio
async def test_get_webcam_url_with_ipv6_hostname():
    # Mock the RepRapFirmware instance
    duet = MagicMock(spec=RepRapFirmware)
    duet.address = "http://[::1]:8080"

    # Mock the download_dwc_file function
    async def mock_download_dwc_file(duet):
        return {
            "main": {
                "webcam": {
                    "url": "http://[HOSTNAME]:8081/0/stream?timestamp=1234567890"
                }
            }
        }

    # Replace the actual download_dwc_file with the mock
    global download_dwc_file
    original_download_dwc_file = download_dwc_file
    meltingplot.duet_simplyprint_connector.cli.autodiscover.download_dwc_file = mock_download_dwc_file
    #download_dwc_file = mock_download_dwc_file

    try:
        # Call the function
        result = await get_webcam_url(duet)

        # Assert the result
        assert result == "http://[::1]:8081/0/stream?timestamp=1234567890"
    finally:
        # Restore the original function
        download_dwc_file = original_download_dwc_file


@pytest.mark.asyncio
async def test_get_webcam_url_with_hostname_and_params():
    # Mock the RepRapFirmware instance
    duet = MagicMock(spec=RepRapFirmware)
    duet.address = "http://duet-hostname:8080"

    # Mock the download_dwc_file function
    async def mock_download_dwc_file(duet):
        return {
            "main": {
                "webcam": {
                    "url": "http://[HOSTNAME]:8081/0/stream?timestamp=1234567890"
                }
            }
        }

    # Replace the actual download_dwc_file with the mock
    global download_dwc_file
    original_download_dwc_file = download_dwc_file
    meltingplot.duet_simplyprint_connector.cli.autodiscover.download_dwc_file = mock_download_dwc_file
    #download_dwc_file = mock_download_dwc_file

    try:
        # Call the function
        result = await get_webcam_url(duet)

        # Assert the result
        assert result == "http://duet-hostname:8081/0/stream?timestamp=1234567890"
    finally:
        # Restore the original function
        download_dwc_file = original_download_dwc_file


@pytest.mark.asyncio
async def test_get_webcam_url_without_hostname():
    # Mock the RepRapFirmware instance
    duet = MagicMock(spec=RepRapFirmware)
    duet.address = "http://duet-hostname:8080"

    # Mock the download_dwc_file function
    async def mock_download_dwc_file(duet):
        return {
            "main": {
                "webcam": {
                    "url": "/webcam"
                }
            }
        }

    # Replace the actual download_dwc_file with the mock
    global download_dwc_file
    original_download_dwc_file = download_dwc_file
    meltingplot.duet_simplyprint_connector.cli.autodiscover.download_dwc_file = mock_download_dwc_file
    #download_dwc_file = mock_download_dwc_file

    try:
        # Call the function
        result = await get_webcam_url(duet)

        # Assert the result
        assert result == "http://duet-hostname/webcam"
    finally:
        # Restore the original function
        download_dwc_file = original_download_dwc_file

def _mock_duet(unique_id_result):
    """Return a RepRapFirmware whose HTTP calls are mocked; rr_model answers per key."""
    duet = RepRapFirmware(address='http://10.42.0.2', password='reprap')
    duet.connect = AsyncMock(return_value={'err': 0})
    duet.close = AsyncMock()
    answers = {
        'boards[0].uniqueId': unique_id_result,
        'network.name': 'My Printer',
    }

    async def rr_model(key=None, **kwargs):
        return {'key': key, 'result': answers[key]}

    duet.rr_model = AsyncMock(side_effect=rr_model)
    return duet


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'unique_id_result',
    ['ABC', [{'uniqueId': 'ABC'}]],
    ids=['rrf', 'dsf-3.7'],
)
async def test_connect_to_duet_queries_unique_id_verbose(monkeypatch, unique_id_result):
    """Since RRF 3.7 boards[].uniqueId is verbose; it is queried on its own with the 'v' flag."""
    duet = _mock_duet(unique_id_result)
    autodiscover = meltingplot.duet_simplyprint_connector.cli.autodiscover
    monkeypatch.setattr(autodiscover, 'RepRapFirmware', lambda **kwargs: duet)
    monkeypatch.setattr(autodiscover, 'get_webcam_url', AsyncMock(return_value=None))
    monkeypatch.setattr(autodiscover, 'get_cookie', AsyncMock(return_value=None))

    result = await autodiscover.connect_to_duet('10.42.0.2', 'reprap')

    assert result['duet_unique_id'] == 'ABC'
    assert result['duet_name'] == 'My Printer'
    duet.rr_model.assert_any_await(key='boards[0].uniqueId', verbose=True)


@pytest.mark.asyncio
async def test_connect_to_duet_without_unique_id(monkeypatch):
    """A Duet that does not report its unique ID cannot be identified and is skipped."""
    duet = _mock_duet(None)
    autodiscover = meltingplot.duet_simplyprint_connector.cli.autodiscover
    monkeypatch.setattr(autodiscover, 'RepRapFirmware', lambda **kwargs: duet)

    assert await autodiscover.connect_to_duet('10.42.0.2', 'reprap') is None
    duet.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'dwc_settings',
    [
        # DWC 3.7 stores its settings at the top level (lab printer, DWC 3.7.1)
        {'schemaVersion': 5, 'webcam': {'enabled': True, 'url': 'http://192.168.172.143/webcam'}},
        # DWC up to 3.6 nests them under 'main'
        {'main': {'webcam': {'url': 'http://192.168.172.143/webcam'}}, 'machine': {}},
    ],
    ids=['dwc-3.7', 'dwc-3.6'],
)
async def test_get_webcam_url_reads_both_dwc_settings_formats(monkeypatch, dwc_settings):
    duet = MagicMock(spec=RepRapFirmware)
    duet.address = 'http://192.168.172.143'
    autodiscover = meltingplot.duet_simplyprint_connector.cli.autodiscover
    monkeypatch.setattr(autodiscover, 'download_dwc_file', AsyncMock(return_value=dwc_settings))

    assert await get_webcam_url(duet) == 'http://192.168.172.143/webcam'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'dwc_settings',
    [
        {'schemaVersion': 5, 'webcam': {'enabled': False, 'url': 'http://192.168.172.143/webcam'}},
        {'schemaVersion': 5, 'webcam': {'enabled': True, 'url': ''}},
        {'main': {'webcam': {'url': ''}}},
        {'main': {}},
        {'schemaVersion': 5},
    ],
    ids=['disabled', 'empty-url', 'empty-url-dwc-3.6', 'no-webcam-dwc-3.6', 'no-webcam-dwc-3.7'],
)
async def test_get_webcam_url_without_webcam(monkeypatch, dwc_settings):
    """Without a webcam no URL is returned, rather than the Duet's own address."""
    duet = MagicMock(spec=RepRapFirmware)
    duet.address = 'http://192.168.172.143'
    autodiscover = meltingplot.duet_simplyprint_connector.cli.autodiscover
    monkeypatch.setattr(autodiscover, 'download_dwc_file', AsyncMock(return_value=dwc_settings))

    assert await get_webcam_url(duet) is None
