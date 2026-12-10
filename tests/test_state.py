"""Tests for the state module."""

import pytest

from simplyprint_ws_client.core.state import PrinterStatus

from meltingplot.duet_simplyprint_connector.duet.object_model import DuetState
from meltingplot.duet_simplyprint_connector.state import (
    duet_state_simplyprint_status_mapping,
    duet_state_simplyprint_status_while_printing_mapping,
    map_duet_state_to_printer_status,
)


@pytest.mark.parametrize(
    'status,expected',
    [
        ('disconnected', PrinterStatus.OFFLINE),
        ('starting', PrinterStatus.NOT_READY),
        ('updating', PrinterStatus.NOT_READY),
        ('off', PrinterStatus.OFFLINE),
        ('halted', PrinterStatus.ERROR),
        ('held', PrinterStatus.OPERATIONAL),
        ('pausing', PrinterStatus.PAUSING),
        ('paused', PrinterStatus.PAUSED),
        ('resuming', PrinterStatus.RESUMING),
        ('cancelling', PrinterStatus.CANCELLING),
        ('processing', PrinterStatus.PRINTING),
        ('simulating', PrinterStatus.OPERATIONAL),
        ('busy', PrinterStatus.OPERATIONAL),
        ('changingTool', PrinterStatus.OPERATIONAL),
        ('idle', PrinterStatus.OPERATIONAL),
    ],
)
def test_map_duet_state_not_printing(status, expected):
    """Test mapping when is_printing=False."""
    assert map_duet_state_to_printer_status(DuetState(status), is_printing=False) == expected


@pytest.mark.parametrize(
    'status,expected',
    [
        ('disconnected', PrinterStatus.OFFLINE),
        ('starting', PrinterStatus.NOT_READY),
        ('updating', PrinterStatus.NOT_READY),
        ('off', PrinterStatus.OFFLINE),
        ('halted', PrinterStatus.ERROR),
        ('held', PrinterStatus.PAUSED),
        ('pausing', PrinterStatus.PAUSING),
        ('paused', PrinterStatus.PAUSED),
        ('resuming', PrinterStatus.RESUMING),
        ('cancelling', PrinterStatus.CANCELLING),
        ('processing', PrinterStatus.PRINTING),
        ('simulating', PrinterStatus.NOT_READY),
        ('busy', PrinterStatus.PRINTING),
        ('changingTool', PrinterStatus.PRINTING),
        ('idle', PrinterStatus.OPERATIONAL),
    ],
)
def test_map_duet_state_while_printing(status, expected):
    """Test mapping when is_printing=True."""
    assert map_duet_state_to_printer_status(DuetState(status), is_printing=True) == expected


def test_every_duet_state_is_mapped():
    """Each known Duet state has a SimplyPrint status in both mappings."""
    for state in DuetState:
        assert state in duet_state_simplyprint_status_mapping
        assert state in duet_state_simplyprint_status_while_printing_mapping


@pytest.mark.parametrize('is_printing', [False, True])
def test_map_unknown_duet_state(is_printing):
    """A status the object model does not know (None) maps to OFFLINE."""
    assert map_duet_state_to_printer_status(None, is_printing) == PrinterStatus.OFFLINE
