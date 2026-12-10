"""Tests for the ATX power supply support (M80/M81, state.atxPower)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from simplyprint_ws_client.core.state import PrinterStatus
from simplyprint_ws_client.core.ws_protocol.events import ConnectionIncomingEvent, ConnectionOutgoingEvent
from simplyprint_ws_client.core.ws_protocol.messages import (
    PeripheralActionDemandData,
    PeripheralDefinitionsMsg,
    PeripheralMsg,
    ServerMsg,
)
from simplyprint_ws_client.core.ws_protocol.models import ClientMsgType, PeripheralAction

from .context import VirtualClient, VirtualConfig
from meltingplot.duet_simplyprint_connector.duet.object_model import ObjectModel

PSU = 'power:psu'
DEFINITIONS = {PSU: {'f': 'rw', 'n': 'ATX power', 'vt': 'bool'}}


def _om(atx_power=None, file_name=None):
    """Return an object model; atxPower is left out when no ATX port is configured, as RRF does."""
    state = {'status': 'idle'}
    if atx_power is not None:
        state.update(atxPower=atx_power, atxPowerPort='out0')
    return ObjectModel({'state': state, 'job': {'file': {'fileName': file_name}}})


@pytest.fixture
def client():
    """Return a VirtualClient with a mocked Duet and the real printer state."""
    config = VirtualConfig(
        id='virtual',
        token='token',
        unique_id='atx_power_test',
        duet_uri='http://example.com',
        duet_password='password',
        duet_unique_id='unique_id',
    )
    with patch.object(VirtualClient, 'initialize_camera_mixin'):
        client = VirtualClient(config=config)
    client.logger = MagicMock()
    client.duet = MagicMock()
    client.duet.gcode = AsyncMock()
    client.duet.model = _om(atx_power=False)
    client.printer.status = PrinterStatus.OPERATIONAL
    return client


def _peripheral_msgs(client):
    msgs, _ = client.consume()
    return [msg for msg in msgs if isinstance(msg, PeripheralMsg)]


# --- object model ---


@pytest.mark.parametrize(
    'state,expected',
    [
        ({'atxPower': True, 'atxPowerPort': 'out0'}, True),
        ({'atxPower': False, 'atxPowerPort': 'out0'}, False),
        ({'atxPower': None, 'atxPowerPort': None}, None),
        ({}, None),
        ({'atxPower': 'on'}, None),
    ],
)
def test_object_model_atx_power(state, expected):
    """state.atxPower is null or missing without a configured ATX power port."""
    assert ObjectModel({'state': state}).atx_power is expected


# --- reporting ---


@pytest.mark.asyncio
async def test_atx_power_reported_as_peripheral(client):
    """The ATX state is reported as the power:psu peripheral."""
    client.send = AsyncMock()
    client.duet.model = _om(atx_power=True)

    await client._update_atx_power()

    (msg,) = _peripheral_msgs(client)
    assert msg.type == ClientMsgType.PERIPHERAL
    assert msg.data == {PSU: {'v': True, 'a': True}}

    client.duet.model = _om(atx_power=False)
    await client._update_atx_power()

    (msg,) = _peripheral_msgs(client)
    assert msg.data == {PSU: {'v': False, 'a': True}}


@pytest.mark.asyncio
async def test_definitions_sent_when_atx_port_appears_and_disappears(client):
    """SimplyPrint learns about the ATX power once it is configured, and when it is gone."""
    client.send = AsyncMock()
    client.duet.model = _om(atx_power=True)

    await client._update_atx_power()
    await client._update_atx_power()

    (call,) = client.send.await_args_list
    assert isinstance(call.args[0], PeripheralDefinitionsMsg)
    assert call.args[0].data == DEFINITIONS

    client.send.reset_mock()
    client.duet.model = _om(atx_power=None)
    await client._update_atx_power()

    (call,) = client.send.await_args_list
    assert call.args[0].data == {}
    assert client.printer.power().available is False
    assert client.get_current_peripheral_definitions() is None


@pytest.mark.asyncio
async def test_no_atx_port_reports_nothing(client):
    """A Duet without ATX power port has no power peripheral."""
    client.send = AsyncMock()
    client.duet.model = _om(atx_power=None)

    await client._update_atx_power()

    client.send.assert_not_awaited()
    assert client.printer.power().state is None
    assert _peripheral_msgs(client) == []


# --- switching ---


@pytest.mark.asyncio
@pytest.mark.parametrize('on,gcode', [(True, 'M80'), (False, 'M81')])
async def test_set_atx_power(client, on, gcode):
    """M80 switches the ATX power on, M81 off."""
    await client._set_atx_power(on)

    client.duet.gcode.assert_awaited_once_with(gcode)


@pytest.mark.asyncio
async def test_set_atx_power_without_atx_port(client):
    """Without ATX power port M80/M81 would only produce an error."""
    client.duet.model = _om(atx_power=None)

    await client._set_atx_power(True)

    client.duet.gcode.assert_not_awaited()


@pytest.mark.asyncio
async def test_atx_power_stays_on_during_a_print(client):
    """Switching the power off during a print would ruin it."""
    client.duet.model = _om(atx_power=True, file_name='0:/gcodes/a.gcode')
    client.printer.status = PrinterStatus.PRINTING

    await client._set_atx_power(False)

    client.duet.gcode.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'action,value,gcode',
    [
        (PeripheralAction.ON, None, 'M80'),
        (PeripheralAction.OFF, None, 'M81'),
        (PeripheralAction.SET, True, 'M80'),
        (PeripheralAction.SET, 0, 'M81'),
    ],
)
async def test_peripheral_action(client, action, value, gcode):
    """The power:psu peripheral is switched with on, off and set."""
    await client.on_peripheral_action(PeripheralActionDemandData(id=PSU, a=action, v=value))

    client.duet.gcode.assert_awaited_once_with(gcode)


@pytest.mark.asyncio
async def test_peripheral_action_unknown_peripheral(client):
    """Other peripherals are not handled."""
    await client.on_peripheral_action(PeripheralActionDemandData(id='light:chamber', a=PeripheralAction.ON))

    client.duet.gcode.assert_not_awaited()


# --- wiring through the SimplyPrint event bus ---


async def _demand(client, data):
    """Deliver a demand from SimplyPrint the way the connection does."""
    sent = []
    client.event_bus.on(ConnectionOutgoingEvent, lambda msg, v: sent.append(msg))
    msg = ServerMsg.model_validate({'type': 'demand', 'data': data}).root
    await client.event_bus.emit(ConnectionIncomingEvent, msg, client.v)
    return sent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'data,gcode',
    [
        ({'demand': 'psu_on'}, 'M80'),
        ({'demand': 'psu_off'}, 'M81'),
        ({'demand': 'peripheral_action', 'id': PSU, 'a': 'on'}, 'M80'),
        ({'demand': 'peripheral_action', 'id': PSU, 'a': 'set', 'v': False}, 'M81'),
    ],
)
async def test_demands_switch_atx_power(client, data, gcode):
    """SimplyPrint's PSU demands and peripheral actions reach the handlers."""
    await _demand(client, data)

    client.duet.gcode.assert_awaited_once_with(gcode)


@pytest.mark.asyncio
async def test_psu_keepalive_does_nothing(client):
    """RRF has no idle power-off timer, so a keepalive must not switch anything."""
    await _demand(client, {'demand': 'psu_keepalive'})

    client.duet.gcode.assert_not_awaited()


@pytest.mark.asyncio
async def test_refresh_peripherals_sends_atx_definition(client):
    """SimplyPrint's refresh_peripherals is answered with the ATX power definition."""
    client._atx_power_configured = True

    (msg,) = await _demand(client, {'demand': 'refresh_peripherals'})

    assert msg.type == ClientMsgType.PERIPHERAL_DEFINITIONS
    assert msg.data == DEFINITIONS
