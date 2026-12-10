"""State Module for Duet SimplyPrint Connector."""

from typing import Optional

from simplyprint_ws_client.core.state import PrinterStatus

from .duet.object_model import DuetState

duet_state_simplyprint_status_mapping = {
    DuetState.disconnected: PrinterStatus.OFFLINE,
    DuetState.starting: PrinterStatus.NOT_READY,
    DuetState.updating: PrinterStatus.NOT_READY,
    DuetState.off: PrinterStatus.OFFLINE,
    DuetState.halted: PrinterStatus.ERROR,
    DuetState.held: PrinterStatus.OPERATIONAL,
    DuetState.pausing: PrinterStatus.PAUSING,
    DuetState.paused: PrinterStatus.PAUSED,
    DuetState.resuming: PrinterStatus.RESUMING,
    DuetState.cancelling: PrinterStatus.CANCELLING,
    DuetState.processing: PrinterStatus.PRINTING,
    DuetState.simulating: PrinterStatus.OPERATIONAL,
    DuetState.busy: PrinterStatus.OPERATIONAL,
    DuetState.changing_tool: PrinterStatus.OPERATIONAL,
    DuetState.idle: PrinterStatus.OPERATIONAL,
}

duet_state_simplyprint_status_while_printing_mapping = {
    DuetState.disconnected: PrinterStatus.OFFLINE,
    DuetState.starting: PrinterStatus.NOT_READY,
    DuetState.updating: PrinterStatus.NOT_READY,
    DuetState.off: PrinterStatus.OFFLINE,
    DuetState.halted: PrinterStatus.ERROR,
    DuetState.held: PrinterStatus.PAUSED,
    DuetState.pausing: PrinterStatus.PAUSING,
    DuetState.paused: PrinterStatus.PAUSED,
    DuetState.resuming: PrinterStatus.RESUMING,
    DuetState.cancelling: PrinterStatus.CANCELLING,
    DuetState.processing: PrinterStatus.PRINTING,
    DuetState.simulating: PrinterStatus.NOT_READY,
    DuetState.busy: PrinterStatus.PRINTING,
    DuetState.changing_tool: PrinterStatus.PRINTING,
    DuetState.idle: PrinterStatus.OPERATIONAL,
}


def map_duet_state_to_printer_status(state: Optional[DuetState], is_printing: bool = False) -> 'PrinterStatus':
    """Map the Duet state to the printer status; an unknown state maps to OFFLINE."""
    status_mapping = (
        duet_state_simplyprint_status_while_printing_mapping if is_printing else duet_state_simplyprint_status_mapping
    )

    return status_mapping.get(state, PrinterStatus.OFFLINE)
