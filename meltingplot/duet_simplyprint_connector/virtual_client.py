"""A virtual client for the SimplyPrint.io Service."""

import asyncio
import io
import json
import pathlib
import platform
import re
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from enum import IntEnum
from typing import Optional, Sequence

import aiohttp
import psutil
from simplyprint_ws_client.const import VERSION as SP_VERSION
from simplyprint_ws_client.core.client import ClientConfigChangedEvent, DefaultClient
from simplyprint_ws_client.core.config import PrinterConfig
from simplyprint_ws_client.core.state import (
    FilamentSensorEnum,
    FileProgressStateEnum,
    JobObjectEntry,
    NotificationEventPayload,
    NotificationEventSeverity,
    PrinterStatus,
)
from simplyprint_ws_client.core.state.models import NotificationEventButtonAction
from simplyprint_ws_client.core.ws_protocol.messages import (
    FileDemandData,
    GcodeDemandData,
    MeshDataMsg,
    ObjectsMsg,
    PeripheralActionDemandData,
    PeripheralDefinitionsMsg,
    PrinterSettingsMsg,
    ResolveNotificationDemandData,
    SkipObjectsDemandData,
)
from simplyprint_ws_client.core.ws_protocol.models import PeripheralAction
from simplyprint_ws_client.shared.camera.mixin import ClientCameraMixin
from simplyprint_ws_client.shared.files.file_download import FileDownload
from simplyprint_ws_client.shared.hardware.physical_machine import PhysicalMachine
from yarl import URL

from . import __version__
from .duet.api import RepRapFirmware
from .duet.model import DuetPrinter, DuetState
from .duet.object_model import Board, BuildObject, Heater, Job, ObjectModel, PercentRange, TimesLeft
from .gcode import GCodeBlock
from .network import get_local_ip_and_mac
from .state import map_duet_state_to_printer_status
from .task import async_supress, async_task
from .watchdog import Watchdog


@dataclass
class VirtualConfig(PrinterConfig):
    """Configuration for the VirtualClient."""

    duet_name: Optional[str] = None
    duet_uri: Optional[str] = None
    duet_password: Optional[str] = None
    duet_unique_id: Optional[str] = None
    webcam_uri: Optional[str] = None


class M291Mode(IntEnum):
    """RepRapFirmware M291 message box modes (S parameter).

    Modes >= OK are blocking and require M292 to acknowledge.
    """

    NONE = 0
    CLOSE = 1
    OK = 2
    OK_CANCEL = 3
    CHOICES = 4
    INTEGER_INPUT = 5
    FLOAT_INPUT = 6
    STRING_INPUT = 7


class VirtualClient(DefaultClient[VirtualConfig], ClientCameraMixin[VirtualConfig]):
    """A Websocket client for the SimplyPrint.io Service."""

    PRINTER_TIMEOUT = 60 * 5  # 5 minutes

    # Duet printer task intervals (seconds)
    DUET_TICK_INTERVAL = 0.5
    DUET_ERROR_RETRY_DELAY = 10
    DUET_RECONNECT_DELAY = 30

    # File upload/download progress boundaries (percent)
    UPLOAD_PROGRESS_START = 50
    UPLOAD_PROGRESS_MAX = 90.0
    DOWNLOAD_PROGRESS_MAX = 50.0
    DOWNLOAD_PROGRESS_DIVISOR = 2.0
    PROGRESS_NEAR_COMPLETE = 99.9
    PROGRESS_MAX = 100.0
    PROGRESS_TIME_FACTOR = 0.025

    # File handling
    AUTO_START_TIMEOUT = 400  # seconds
    CANCEL_PAUSE_TIMEOUT = 120  # seconds
    CANCEL_PAUSE_POLL_INTERVAL = 0.5  # seconds
    FILE_INFO_TIMEOUT = 10  # seconds
    FILE_PROGRESS_UPDATE_INTERVAL = 5  # seconds
    UPLOAD_MAX_RETRIES = 3
    UPLOAD_RETRY_STATUSES = {401, 500, 503}
    # Only 401 means the Duet session is gone. Reconnecting on 500/503 would
    # claim a second of the board's eight session slots next to a live one.
    UPLOAD_REAUTH_STATUSES = {401}
    UPLOAD_RETRY_DELAY = 5  # seconds

    # Temperatures
    DEFAULT_AMBIENT_TEMPERATURE = 20  # Celsius

    # Connector status
    CONNECTOR_STATUS_INTERVAL = 120  # seconds

    # Job info
    JOB_STARTED_DURATION_THRESHOLD = 10  # seconds

    # SimplyPrint peripheral definition of the ATX power supply: read/write, on or off
    ATX_POWER_DEFINITION = {'f': 'rw', 'n': 'ATX power', 'vt': 'bool'}

    duet: DuetPrinter
    watchdog: Watchdog

    _last_messagebox_seq: int = -1
    _last_build_objects: Optional[tuple] = None
    _atx_power_configured: bool = False
    _duet_task: Optional[asyncio.Task] = None
    _status_task: Optional[asyncio.Task] = None

    def __init__(self, *args, **kwargs) -> None:
        """Initialize the client."""
        super().__init__(*args, **kwargs)
        self.initialize_camera_mixin(**kwargs)

    async def init(self) -> None:
        """Initialize the client."""
        self.logger.info('Initializing the client')

        try:
            await self._initialize_tasks()
            if self.config.webcam_uri:
                self.camera_uri = URL(self.config.webcam_uri)
            await self._initialize_printer_info()
            await self._initialize_duet()
        except Exception as e:
            self.logger.exception(
                "An exception occurred while initializing the client",
                exc_info=e,
            )
            # TODO log to sentry
            self.active = False

    async def _initialize_duet(self) -> None:
        """Initialize the Duet printer."""
        if not self.config.duet_uri.startswith(('http://', 'https://')):
            self.config.duet_uri = f'http://{self.config.duet_uri}'
            await self.event_bus.emit(ClientConfigChangedEvent)

        duet_api = RepRapFirmware(
            address=self.config.duet_uri,
            password=self.config.duet_password,
            logger=self.logger.getChild('duet_api'),
        )

        self._reset_printer_timeout()

        self.duet = DuetPrinter(
            logger=self.logger.getChild('duet'),
            api=duet_api,
        )

        self.duet.events.on('connect', self._duet_on_connect)
        self.duet.events.on('objectmodel', self._duet_on_objectmodel)
        self.duet.events.on('state', self._duet_on_state)

    async def _initialize_tasks(self) -> None:
        """Initialize background tasks."""
        self._background_task = set()
        self._is_stopped = False

    async def _initialize_printer_info(self) -> None:
        """Initialize the printer info."""
        self.printer.info.core_count = psutil.cpu_count(logical=False)
        self.printer.info.total_memory = psutil.virtual_memory().total
        self.printer.info.hostname = socket.getfqdn()
        self.printer.info.os = "Meltingplot Duet Connector v{!s}".format(__version__)
        self.printer.info.sp_version = SP_VERSION
        self.printer.info.python_version = platform.python_version()
        if self.config.in_setup:
            self.printer.info.machine = self.config.duet_name or self.config.duet_uri
        else:
            self.printer.info.machine = PhysicalMachine.machine()
        self.printer.webcam_info.connected = self.config.webcam_uri is not None

    async def _duet_on_connect(self) -> None:
        """Connect to the Duet board."""
        self._reset_printer_timeout()
        if self.config.in_setup:
            await self.duet.gcode(
                f'M291 P"Code: {self.config.short_id}" R"Simplyprint.io Setup" S2',
            )
        else:
            await self._check_and_set_cookie()

        if self.config.duet_unique_id is None:
            await self._set_duet_unique_id(self.duet.unique_id)
        else:
            self._validate_duet_unique_id(self.duet.unique_id)

        model = self.duet.model
        self._set_printer_name(model.network_name)
        self._set_firmware_info(model.board)

    async def _duet_on_state(self, old_state) -> None:
        """Handle State changes."""
        self.logger.debug(f"Duet state changed from {old_state} to {self.duet.state}")

    async def _set_duet_unique_id(self, unique_id: Optional[str]) -> None:
        """Set the unique ID if it is not set and emit an event to notify the client."""
        if unique_id is None:
            self.logger.warning('The Duet did not report its unique ID')
            return
        self.config.duet_unique_id = unique_id
        await self.event_bus.emit(ClientConfigChangedEvent)

    def _validate_duet_unique_id(self, unique_id: Optional[str]) -> None:
        """Validate the unique ID."""
        if self.config.duet_unique_id != unique_id:
            self.logger.error(
                'Unique ID mismatch: {0} != {1}'.format(self.config.duet_unique_id, unique_id),
            )
            self.printer.status = PrinterStatus.OFFLINE
            raise ValueError('Unique ID mismatch')

    def _set_printer_name(self, network_name: Optional[str]) -> None:
        """Set the printer name."""
        if network_name is None:
            return
        name_search = re.search(
            r'(meltingplot)([-\. ])(MBL[ -]?[0-9]{3})([ -]{0,3})(\w{6})?[ ]?(\w+)?',
            network_name,
            re.I,
        )
        try:
            printer_name = name_search.group(3).replace('-', ' ').strip()
            self.printer.firmware.machine_name = f"Meltingplot {printer_name}"
        except (AttributeError, IndexError):
            self.printer.firmware.machine_name = network_name

    def _set_firmware_info(self, board: Board) -> None:
        """Set the firmware information."""
        self.printer.firmware.name = board.firmware_name
        self.printer.firmware.version = board.firmware_version
        self.printer.set_api_info("Duet", __version__)
        self.printer.set_ui_info("Duet", __version__)

    async def _duet_on_objectmodel(self, old_om: Optional[dict]) -> None:
        """Handle Objectmodel changes."""
        self._reset_printer_timeout()
        await self._update_printer_status()
        await self._update_filament_sensor()
        await self._mesh_compensation_status(old_model=ObjectModel(old_om))
        await self._update_temperatures()

        if await self._is_printing():
            await self._update_job_info()

        await self._handle_heater_faults()
        await self._handle_messagebox()
        await self._update_atx_power()

    def _reset_printer_timeout(self):
        """Reset the printer timeout to 5 minutes from now."""
        self._printer_timeout = time.time() + self.PRINTER_TIMEOUT

    @async_task
    async def _duet_printer_task(self):
        """Duet Printer task."""
        while not self._is_stopped:
            try:
                if self._printer_timeout < time.time():
                    self.printer.status = PrinterStatus.OFFLINE
                    await self.duet.close()
                await self._ensure_duet_connection()
                await self.duet.tick()
                await asyncio.sleep(self.DUET_TICK_INTERVAL)
            except (TimeoutError, asyncio.TimeoutError):
                continue
            except asyncio.CancelledError as e:
                await self.duet.close()
                raise e
            except Exception:
                self.logger.exception(
                    "An exception occurred while ticking duet printer",
                )
                # TODO: log to sentry
                await asyncio.sleep(self.DUET_ERROR_RETRY_DELAY)

    async def _ensure_duet_connection(self):
        """Ensure the Duet connection is active."""
        try:
            if not self.duet.connected():
                await self.duet.connect()
        except (
            aiohttp.ClientConnectionError,
            aiohttp.ClientResponseError,
            TimeoutError,
        ):
            self.logger.debug('Failed to connect to Duet')
            await self.duet.close()
            await asyncio.sleep(self.DUET_RECONNECT_DELAY)
            raise TimeoutError

    async def on_connected(self, _) -> None:
        """Connect to Simplyprint.io."""
        self.logger.info('Connected to Simplyprint.io')

        self.use_running_loop()
        self._is_stopped = False

        # on_connected fires on every SimplyPrint websocket reconnect, while
        # on_remove_connection only fires when the printer is removed. Start
        # each loop once, otherwise every reconnect adds another Duet poller.
        if self._duet_task is None or self._duet_task.done():
            self._duet_task = await self._duet_printer_task()
        if self._status_task is None or self._status_task.done():
            self._status_task = await self._connector_status_task()

    async def on_remove_connection(self, _) -> None:
        """Remove the connection."""
        self.logger.info('Disconnected from Simplyprint.io')
        self._is_stopped = True
        for task in self._background_task:
            task.cancel()
        self._duet_task = None
        self._status_task = None

    async def on_printer_settings(
        self,
        event: PrinterSettingsMsg,
    ) -> None:
        """Update the printer settings."""
        self.logger.debug("Printer settings: %s", event.data)

    @async_task
    async def deferred_gcode(self, event: GcodeDemandData) -> None:
        """
        Defer the GCode event.

        List of GCodes received from SP
        M104 S1 Tool heater on
        M140 S1 Bed heater on
        M106 Fan on
        M107 Fan off
        M221 S1 control flow rate
        M220 S1 control speed factor
        G91
        G1 E10
        G90
        G1 X10
        G1 Y10
        G1 Z10
        G28 Z
        G28 XY
        G29
        M18
        M17
        M190
        M109
        M155 # not supported by reprapfirmware
        M701 S"filament name" load filament
        M702 unload filament
        """
        self.logger.debug("Received Gcode: {!r}".format(event.list))

        gcode = GCodeBlock().parse(event.list)
        self.logger.debug("Parsed Gcode: {!r}".format(gcode))

        allowed_commands = [
            'M17',
            'M18',
            'M104',
            'M106',
            'M107',
            'M109',
            'M112',
            'M140',
            'M190',
            'M220',
            'M221',
            'M291',
            'M562',
            'M701',
            'M702',
            'M290',
            'G1',
            'G28',
            'G29',
            'G90',
            'G91',
        ]

        response = []

        for item in gcode.code:
            if item.code in allowed_commands and not self.config.in_setup:
                response.append(await self.duet.gcode(item.compress()))
            elif item.code == 'M300' and self.config.in_setup:
                response.append(
                    await self.duet.gcode(
                        f'M291 P"Simplyprint.io Code: {self.config.short_id}" R"Simplyprint Identification" S2',
                    ),
                )
            elif item.code == 'M997':
                await self._perform_self_upgrade()
            else:
                response.append('{!s} G-Code blocked'.format(item.code))
                # TODO: notify sentry

    async def _perform_self_upgrade(self) -> None:
        """Perform self-upgrade and restart the API."""
        self.logger.info('Performing self upgrade')
        try:
            subprocess.check_call(
                [
                    sys.executable,
                    '-m',
                    'pip',
                    'install',
                    '--upgrade',
                    'meltingplot.duet_simplyprint_connector',
                ],
            )
        except subprocess.CalledProcessError as e:
            self.logger.error('Error upgrading: {0}'.format(e))
            # TODO: notify sentry
        self.logger.info("Restarting API")
        # Since the API runs as a systemd service, we can restart it by terminating the process.
        raise KeyboardInterrupt()

    async def on_gcode(self, event: GcodeDemandData) -> None:
        """
        Receive GCode from SP and send GCode to duet.

        The GCode is checked for allowed commands and then sent to the Duet.
        """
        await self.deferred_gcode(event)

    def _upload_file_progress(self, progress: float) -> None:
        """Update the file upload progress."""
        # constrains the progress from UPLOAD_PROGRESS_START to UPLOAD_PROGRESS_MAX %
        self.printer.file_progress.percent = min(
            round(
                self.UPLOAD_PROGRESS_START +
                (max(0, min(self.UPLOAD_PROGRESS_START, progress / self.DOWNLOAD_PROGRESS_DIVISOR))),
                0,
            ),
            self.UPLOAD_PROGRESS_MAX,
        )

    async def _auto_start_file(self, filename: str) -> None:
        """Auto start the file after it has been uploaded."""
        self.logger.debug(f"Auto starting file {filename}")
        self.printer.job_info.filename = filename
        timeout = time.time() + self.AUTO_START_TIMEOUT

        while timeout > time.time():
            try:
                response = await self.duet.fileinfo(
                    filepath=f"0:/gcodes/{filename}",
                    timeout=aiohttp.ClientTimeout(total=self.FILE_INFO_TIMEOUT),
                )
                self.logger.debug(f"File info response: {response}")
                break
            except (
                FileNotFoundError,
                aiohttp.ClientResponseError,
                aiohttp.ClientConnectionError,
                TimeoutError,
                asyncio.TimeoutError,
            ):
                self.logger.exception("An exception occurred while checking if file is ready")
                pass

            timeleft = self.FILE_INFO_TIMEOUT - ((timeout - time.time()) * self.PROGRESS_TIME_FACTOR)
            self.printer.file_progress.percent = min(
                self.PROGRESS_NEAR_COMPLETE,
                (self.UPLOAD_PROGRESS_MAX + timeleft),
            )

            await asyncio.sleep(1)
        else:
            raise TimeoutError('Timeout while waiting for file to be ready')

        asyncio.create_task(self.on_start_print(None))

    @async_task
    async def _fileprogress_task(self) -> None:
        """
        Periodically send file upload progress updates.

        This task ensures that file upload progress is sent every 5 seconds to prevent
        timeouts on clients with low bandwidth. The progress step between 0.5% can exceed
        the default timeout of 30 seconds, so frequent updates are necessary.
        """
        while not self._is_stopped and self.printer.file_progress.state == FileProgressStateEnum.DOWNLOADING:
            self.printer.file_progress.model_set_changed("state", "percent")
            await asyncio.sleep(self.FILE_PROGRESS_UPDATE_INTERVAL)

    async def _recover_from_upload_error(
        self,
        error: aiohttp.ClientResponseError,
    ) -> None:
        """Prepare for another upload attempt after a retriable error."""
        if error.status in self.UPLOAD_REAUTH_STATUSES:
            # The Duet session is gone, so a new one costs us nothing.
            await self.duet.api.reconnect()
        else:
            # The session is still alive and the board is merely busy.
            # Reconnecting here would occupy a second of its eight slots.
            await asyncio.sleep(self.UPLOAD_RETRY_DELAY)

    @async_task
    @async_supress
    async def _download_file_from_sp_and_upload_to_duet(
        self,
        event: FileDemandData,
    ) -> None:
        """Download a file from Simplyprint.io and upload it to the printer."""
        self.logger.debug(f"Downloading file from {event.url}")
        downloader = FileDownload(self)

        self.printer.file_progress.state = FileProgressStateEnum.DOWNLOADING
        self.printer.file_progress.percent = 0.0

        # Initiate the file progress task to send updates every 10 seconds.
        await self._fileprogress_task()

        with tempfile.NamedTemporaryFile(suffix='.gcode') as f:
            async for chunk in downloader.download(
                data=event,
                clamp_progress=(
                    lambda x: float(max(0.0, min(self.DOWNLOAD_PROGRESS_MAX, x / self.DOWNLOAD_PROGRESS_DIVISOR)))
                ),
            ):
                f.write(chunk)

            f.seek(0)
            prefix = '0:/gcodes/'

            for attempt in range(self.UPLOAD_MAX_RETRIES):
                try:
                    # Ensure progress updates are sent during the upload process.
                    await self.duet.upload_stream(
                        filepath=f'{prefix}{event.file_name}',
                        file=f,
                        progress=self._upload_file_progress,
                    )
                    break
                except IOError:
                    self.printer.file_progress.state = FileProgressStateEnum.ERROR
                    return
                except aiohttp.ClientResponseError as e:
                    if e.status in self.UPLOAD_RETRY_STATUSES:
                        self.logger.warning(
                            "Upload failed with %d, retrying (attempt %d/%d)",
                            e.status,
                            attempt + 1,
                            self.UPLOAD_MAX_RETRIES,
                        )
                        f.seek(0)
                        await self._recover_from_upload_error(e)
                    else:
                        self.logger.exception(
                            "An exception occurred while uploading file to Duet",
                            exc_info=e,
                        )
                        raise e
            else:
                self.logger.error("Upload failed after %d retries", self.UPLOAD_MAX_RETRIES)
                self.printer.file_progress.state = FileProgressStateEnum.ERROR
                return

        if event.auto_start:
            await self._auto_start_file(event.file_name)

        skip_objects = getattr(event, 'skip_objects', None)
        if skip_objects:
            self.logger.info(f"Pre-skipping objects from file demand: {skip_objects}")
            for obj_id in skip_objects:
                await self.duet.gcode(f"M486 P{obj_id}")

        self.printer.file_progress.percent = self.PROGRESS_MAX
        self.printer.file_progress.state = FileProgressStateEnum.READY

    async def on_file(self, data: FileDemandData) -> None:
        """Download a file from Simplyprint.io to the printer."""
        self.logger.debug(f"on_file called with {data}")
        await self._download_file_from_sp_and_upload_to_duet(event=data)

    async def on_start_print(self, _) -> None:
        """Start the print job."""
        await self.duet.gcode(
            f'M23 "0:/gcodes/{self.printer.job_info.filename}"',
        )
        await self.duet.gcode('M24')

    async def on_pause(self, _) -> None:
        """Pause the print job."""
        await self.duet.gcode('M25')

    async def on_resume(self, _) -> None:
        """Resume the print job."""
        await self.duet.gcode('M24')

    async def on_cancel(self, _) -> None:
        """Cancel the print job."""
        await self._cancel_print()

    @async_task
    async def _cancel_print(self) -> None:
        """Pause, wait until paused, then cancel.

        RRF only cancels a print with M0 once it is paused. Over the DCS socket
        codes are submitted asynchronously, so M0 sent right after M25 runs
        while the job is still pausing and is ignored; wait for the pause.
        """
        await self.duet.gcode('M25')
        deadline = time.monotonic() + self.CANCEL_PAUSE_TIMEOUT
        while self.duet.state in (DuetState.processing, DuetState.pausing) and time.monotonic() < deadline:
            await asyncio.sleep(self.CANCEL_PAUSE_POLL_INTERVAL)
        await self.duet.gcode('M0')

    async def on_skip_objects(self, data: SkipObjectsDemandData) -> None:
        """Skip (cancel) objects during a print via M486."""
        self.logger.info(f"Skipping objects: {data.objects}")
        for obj_id in data.objects:
            await self.duet.gcode(f"M486 P{obj_id}")

    # psu_keepalive needs no handler: RRF has no idle timer that would switch the ATX power off.

    async def on_psu_on(self, _) -> None:
        """Switch the ATX power supply on."""
        await self._set_atx_power(True)

    async def on_psu_off(self, _) -> None:
        """Switch the ATX power supply off."""
        await self._set_atx_power(False)

    async def on_peripheral_action(self, data: PeripheralActionDemandData) -> None:
        """Switch a peripheral; the ATX power supply is the only one."""
        if data.id != self.printer.power().peripheral_id:
            self.logger.warning(f"Unknown peripheral {data.id!r}")
            return
        if data.action == PeripheralAction.SET:
            on = bool(data.value)
        else:
            on = data.action == PeripheralAction.ON
        await self._set_atx_power(on)

    async def _set_atx_power(self, on: bool) -> None:
        """Switch the ATX power supply with M80 or M81."""
        if self.duet.model.atx_power is None:
            self.logger.warning('ATX power switch requested, but the Duet has no ATX power port configured')
            return
        if not on and await self._is_printing():
            self.logger.warning('Refusing to switch the ATX power off during a print')
            return
        await self.duet.gcode('M80' if on else 'M81')

    def get_current_peripheral_definitions(self) -> Optional[dict]:
        """Describe the peripherals SimplyPrint can show and switch."""
        if not self._atx_power_configured:
            return None
        return {self.printer.power().peripheral_id: self.ATX_POWER_DEFINITION}

    async def _update_atx_power(self) -> None:
        """Report the ATX power supply to SimplyPrint as peripheral."""
        atx_power = self.duet.model.atx_power
        configured = atx_power is not None

        if configured != self._atx_power_configured:
            # SimplyPrint asks for the definitions on connect; tell it when the ATX port is (un)configured later.
            self._atx_power_configured = configured
            await self.send(
                PeripheralDefinitionsMsg(data=self.get_current_peripheral_definitions() or {}),
                skip_dispatch=True,
            )

        psu = self.printer.power()
        if configured:
            psu.set(atx_power, available=True)
        elif psu.state is not None:
            psu.update(available=False)

    async def _update_skipped_objects(self, job: Job) -> None:
        """Report build object state back to SimplyPrint."""
        if job.current_object is not None:
            self.printer.job_info.object = job.current_object

        self.printer.job_info.skipped_objects = job.skipped_objects

        await self._send_build_objects(job.objects)

    async def _send_build_objects(self, build_objects: Sequence[Optional[BuildObject]]) -> None:
        """Send build object definitions to SimplyPrint via ObjectsMsg.

        Only sends when the object list has changed since the last call.
        """
        if not build_objects:
            return

        build_objects = tuple(build_objects)
        if build_objects == self._last_build_objects:
            return

        self._last_build_objects = build_objects

        entries = []
        for idx, obj in enumerate(build_objects):
            if obj is None:
                continue
            entry = JobObjectEntry(id=idx, name=obj.name)

            if obj.bounds is not None:
                x_min, y_min, x_max, y_max = obj.bounds
                entry.bbox = [x_min, y_min, x_max, y_max]
                entry.center = [(x_min + x_max) / 2.0, (y_min + y_max) / 2.0]

            entries.append(entry)

        await self.send(ObjectsMsg(data={"objects": entries}))

    async def _handle_heater_faults(self) -> None:
        """Handle heater faults and send notifications to SimplyPrint."""
        retained_events = []

        for heater_idx, heater in enumerate(self.duet.model.heaters):
            if heater is None or not heater.is_fault:
                continue

            self.logger.error(f"Heater {heater_idx} is in fault state")
            self.printer.status = PrinterStatus.ERROR

            event_key = ("heater_fault", heater_idx)
            self.logger.debug(f"Creating heater fault notification for heater {heater_idx}")
            event = self.printer.notifications.keyed(
                event_key,
                severity=NotificationEventSeverity.ERROR,
                payload=NotificationEventPayload(
                    title="Heater Fault",
                    message=f"Heater fault on heater {heater_idx}."
                    " Only clear the fault if you are sure it is safe!",
                    data={"heater": heater_idx},
                    actions={"reset": NotificationEventButtonAction(label="Reset fault")},
                ),
            )
            self.logger.debug(f"Heater fault notification created: event_id={event.event_id}")
            retained_events.append(event_key)

        self.printer.notifications.filter_retain_keys(
            lambda x: isinstance(x, tuple) and x[0] == "heater_fault",
            *retained_events,
        )

    async def _handle_messagebox(self) -> None:
        """Forward Duet M291 message boxes to SimplyPrint as notifications.

        Supports M291 modes S0-S7:
        S0: Non-blocking, no buttons
        S1: Non-blocking, close button
        S2: Blocking, OK button (M292 S{seq})
        S3: Blocking, OK + Cancel (M292 S{seq} or M292 P1 S{seq})
        S4: Blocking, custom choices (M292 P0 R{index} S{seq})
        S5: Blocking, integer input (M292 P0 R{value} S{seq})
        S6: Blocking, float input (M292 P0 R{value} S{seq})
        S7: Blocking, string input (M292 P0 R"{value}" S{seq})
        """
        messagebox = self.duet.model.message_box
        retained_events = []

        if messagebox is not None:
            raw_seq = messagebox.seq
            mode = messagebox.mode
            title = messagebox.title or 'Printer Message'
            message = messagebox.message
            choices = messagebox.choices
            default = messagebox.default

            # RRF < 3.5 does not provide seq; use content hash for deduplication.
            dedup_key = raw_seq if raw_seq is not None else hash((mode, title, message))
            event_key = ("messagebox", dedup_key)

            if dedup_key != self._last_messagebox_seq:
                self._last_messagebox_seq = dedup_key

                self.logger.debug(
                    f"New message box: seq={raw_seq} mode={mode} title={title!r}"
                    f" message={message!r} choices={choices} default={default}",
                )

                actions = self._messagebox_actions(mode, choices, default)
                # the UI for Warning and Error is not made for actions
                severity = (NotificationEventSeverity.ERROR if mode >= M291Mode.OK else NotificationEventSeverity.INFO)

                self.logger.debug(f"Message box actions: {list(actions.keys())}")

                event = self.printer.notifications.keyed(
                    event_key,
                    severity=severity,
                    payload=NotificationEventPayload(
                        title=title,
                        message=message,
                        actions=actions if actions else None,
                        data={
                            "mode": mode,
                            "seq": raw_seq,
                            "default": default,
                        },
                    ),
                )
                self.logger.debug(f"Message box notification created: event_id={event.event_id}")
            retained_events.append(event_key)

        self.printer.notifications.filter_retain_keys(
            lambda x: isinstance(x, tuple) and x[0] == "messagebox",
            *retained_events,
        )

    @staticmethod
    def _messagebox_actions(mode, choices, default):
        """Build notification actions for a Duet M291 message box mode."""
        actions = {}
        if mode == M291Mode.CLOSE:
            actions["close"] = NotificationEventButtonAction(label="Close")
        elif mode == M291Mode.OK:
            actions["ok"] = NotificationEventButtonAction(label="OK")
        elif mode == M291Mode.OK_CANCEL:
            actions["ok"] = NotificationEventButtonAction(label="OK")
            actions["cancel"] = NotificationEventButtonAction(label="Cancel")
        elif mode == M291Mode.CHOICES and choices:
            for idx, choice in enumerate(choices):
                actions[f"choice_{idx}"] = NotificationEventButtonAction(label=choice)
        elif mode in (M291Mode.INTEGER_INPUT, M291Mode.FLOAT_INPUT) and default is not None:
            actions["default"] = NotificationEventButtonAction(label=f"Use default ({default})")
            actions["cancel"] = NotificationEventButtonAction(label="Cancel")
        elif mode == M291Mode.STRING_INPUT and default is not None:
            actions["default"] = NotificationEventButtonAction(label=f'Use default ("{default}")')
            actions["cancel"] = NotificationEventButtonAction(label="Cancel")
        return actions

    async def on_resolve_notification(self, data: ResolveNotificationDemandData) -> None:
        """Handle notification responses from SimplyPrint.

        Overrides the base DefaultClient handler to directly process
        heater fault and messagebox responses instead of relying on
        the wait_for_response() future mechanism.
        """
        self.logger.debug(
            f"Received resolve_notification: event_id={data.event_id} action={data.action}",
        )

        event = self.printer.notifications.notifications.get(data.event_id)
        if event is None:
            self.logger.warning(f"No notification event found for event_id={data.event_id}")
            return

        payload_data = event.payload.data or {}

        # Handle heater fault response
        if "heater" in payload_data and data.action == "reset":
            heater_idx = payload_data["heater"]
            self.logger.info(f"Resetting heater {heater_idx} fault via user request")
            await self.duet.gcode(f"M562 P{heater_idx}")
            return

        # Handle messagebox response
        if "mode" in payload_data:
            mode = payload_data["mode"]
            raw_seq = payload_data.get("seq")
            default = payload_data.get("default")
            seq_param = f" S{raw_seq}" if raw_seq is not None else ""

            if data.action == "cancel":
                cmd = f"M292 P1{seq_param}"
                self.logger.info(f"Message box cancelled by user, sending {cmd}")
                await self.duet.gcode(cmd)
            elif mode == M291Mode.CHOICES and data.action.startswith("choice_"):
                choice_idx = data.action.split("_", 1)[1]
                cmd = f"M292 P0 R{{{choice_idx}}}{seq_param}"
                self.logger.info(f"Message box choice {choice_idx} selected, sending {cmd}")
                await self.duet.gcode(cmd)
            elif mode in (M291Mode.INTEGER_INPUT, M291Mode.FLOAT_INPUT) and data.action == "default":
                cmd = f"M292 P0 R{{{default}}}{seq_param}"
                self.logger.info(f"Message box default {default} accepted, sending {cmd}")
                await self.duet.gcode(cmd)
            elif mode == M291Mode.STRING_INPUT and data.action == "default":
                cmd = f'M292 P0 R{{"{default}"}}{seq_param}'
                self.logger.info(f'Message box default "{default}" accepted, sending {cmd}')
                await self.duet.gcode(cmd)
            else:
                cmd = f"M292{seq_param}"
                self.logger.info(f"Message box acknowledged, sending {cmd}")
                await self.duet.gcode(cmd)
            return

    async def _update_temperatures(self) -> None:
        """Update the printer temperatures."""
        model = self.duet.model
        self._set_temperature(self.printer.bed.temperature, model.bed_heater)

        for tool_idx, tool in enumerate(self.printer.tools):
            self._set_temperature(tool.temperature, model.tool_heater(tool_idx))

        self.printer.ambient_temperature.ambient = self.DEFAULT_AMBIENT_TEMPERATURE

    @staticmethod
    def _set_temperature(temperature, heater: Optional[Heater]) -> None:
        """Report a heater's temperatures, 0 if the heater is missing."""
        if heater is None or heater.current is None:
            temperature.actual = 0.0
            temperature.target = 0.0
            return
        temperature.actual = heater.current
        temperature.target = heater.target

    async def _check_and_set_cookie(self) -> None:
        """Write the connector cookie to the printer."""
        self.logger.debug('Setting connector cookie')
        cookie_data = {
            'hostname': self.printer.info.hostname,
            'ip': self.printer.info.local_ip,
            'mac': self.printer.info.mac,
        }
        cookie_json = json.dumps(cookie_data).encode('utf-8')
        # The cookie only helps autodiscovery; failing to write it must not
        # abort the rest of the connect handler (firmware/version info).
        try:
            await self.duet.upload_stream(
                filepath='0:/sys/simplyprint-connector.json',
                file=io.BytesIO(cookie_json),
            )
        except (IOError, asyncio.TimeoutError, aiohttp.ClientError) as e:
            self.logger.warning(f"Failed to write connector cookie: {e}")

    @async_task
    async def _mesh_compensation_status(self, old_model: ObjectModel) -> None:
        """Task to check for mesh compensation changes and send mesh data to SimplyPrint."""
        mesh_file = self.duet.model.mesh_file

        if mesh_file is not None and old_model.mesh_file != mesh_file:
            try:
                await self._send_mesh_data()
            except Exception as e:
                self.logger.exception(
                    "An exception occurred while sending mesh data",
                    exc_info=e,
                )

    async def _send_mesh_data(self) -> None:
        bed = await self.duet.heightmap()

        data = {
            'mesh_min': [bed['y_min'], bed['x_min']],
            'mesh_max': [bed['y_max'], bed['x_max']],
            'mesh_matrix': bed['mesh_data'],
        }

        # mesh data is matrix of y,x and z
        await self.send(
            MeshDataMsg(data=data),
        )

    async def _update_cpu_and_memory_info(self) -> None:
        loop = asyncio.get_running_loop()
        self.printer.cpu_info.usage = await loop.run_in_executor(None, psutil.cpu_percent, 1)
        try:
            temps = psutil.sensors_temperatures()
            for key in ('coretemp', 'cpu_thermal', 'k10temp', 'zenpower'):
                if key in temps and temps[key]:
                    self.printer.cpu_info.temp = temps[key][0].current
                    break
            else:
                self.printer.cpu_info.temp = 0.0
        except (KeyError, AttributeError, IndexError):
            self.printer.cpu_info.temp = 0.0
        self.printer.cpu_info.memory = psutil.virtual_memory().percent

    async def _update_printer_status(self) -> None:
        old_printer_state = self.printer.status
        is_printing = await self._is_printing()
        self.printer.status = map_duet_state_to_printer_status(self.duet.model.status, is_printing)

        if self.printer.status == PrinterStatus.CANCELLING and old_printer_state == PrinterStatus.PRINTING:
            self.printer.job_info.cancelled = True
        elif self.printer.status == PrinterStatus.OPERATIONAL:
            if self.printer.job_info.started or old_printer_state == PrinterStatus.PRINTING:
                await self._mark_job_as_finished()

    async def _mark_job_as_finished(self) -> None:
        """Mark the current job as finished."""
        self.printer.job_info.finished = True
        self.printer.job_info.progress = self.PROGRESS_MAX
        self._last_build_objects = None

    @async_task
    async def _connector_status_task(self) -> None:
        """Task to gather connector infos and send data to SimplyPrint."""
        while not self._is_stopped:
            await self._update_cpu_and_memory_info()
            self._update_network_info()
            await asyncio.sleep(self.CONNECTOR_STATUS_INTERVAL)

    def _update_network_info(self) -> None:
        """Update the network information."""
        netinfo = get_local_ip_and_mac()
        self.printer.info.local_ip = netinfo.ip
        self.printer.info.mac = netinfo.mac

    async def _update_filament_sensor(self) -> None:
        for monitor in self.duet.model.filament_monitors:
            if not monitor.enabled:
                continue

            self.printer.settings.has_filament_settings = True
            if monitor.is_ok:
                self.printer.filament_sensor.state = FilamentSensorEnum.LOADED
            else:
                self.printer.filament_sensor.state = FilamentSensorEnum.RUNOUT
                break  # only one sensor is needed

            calibrated = monitor.calibrated
            configured = monitor.configured or PercentRange()
            if calibrated and self.printer.status == PrinterStatus.PAUSED:
                if (
                    calibrated.percent_min < configured.percent_min or calibrated.percent_max < configured.percent_max
                ):
                    self.printer.filament_sensor.state = FilamentSensorEnum.RUNOUT
                    break  # only one sensor is needed

    async def _is_printing(self) -> bool:
        """Check if the printer is currently printing."""
        if self.printer.status in {
            PrinterStatus.PRINTING,
            PrinterStatus.PAUSED,
            PrinterStatus.PAUSING,
            PrinterStatus.RESUMING,
        }:
            return True

        return self.duet.model.job.file_name is not None

    async def _update_times_left(self, times_left: TimesLeft) -> None:
        self.printer.job_info.time = times_left.filament or times_left.slicer or times_left.file or 0

    async def _update_job_info(self) -> None:
        job = self.duet.model.job

        await self._update_job_progress(job)
        await self._update_times_left(job.times_left)
        await self._update_job_filename(job)
        await self._update_job_layer(job)
        await self._update_skipped_objects(job)

    async def _update_job_progress(self, job: Job) -> None:
        total_filament_required = sum(job.filament_required)
        if job.raw_extrusion is None or total_filament_required <= 0:
            self.printer.job_info.progress = 0.0
            return
        self.printer.job_info.progress = min(
            job.raw_extrusion * self.PROGRESS_MAX / total_filament_required,
            self.PROGRESS_MAX,
        )
        self.printer.job_info.filament = round(job.raw_extrusion, None)

    async def _update_job_filename(self, job: Job) -> None:
        if job.file_name is None:
            return
        self.printer.job_info.filename = pathlib.PurePath(job.file_name).name
        if job.duration is not None and job.duration < self.JOB_STARTED_DURATION_THRESHOLD:
            self.printer.job_info.started = True

    async def _update_job_layer(self, job: Job) -> None:
        self.printer.job_info.layer = job.layer or 0

    async def tick(self, _) -> None:
        """Update the client state."""
        await self.watchdog.reset()  # Reset the watchdog timer
        try:
            await self.send_ping()
        except Exception as e:
            self.logger.exception(
                "An exception occurred while ticking the client state",
                exc_info=e,
            )

    async def halt(self) -> None:
        """Halt the client."""
        self.logger.debug('halting the client')
        self._is_stopped = True
        for task in self._background_task:
            task.cancel()
        await self.duet.close()

    async def teardown(self) -> None:
        """Teardown the client."""
        pass

    async def on_api_restart(self) -> None:
        """Restart the API."""
        self.logger.info("Restarting API")
        # the api is running as a systemd service, so we can just restart the service
        # by terminating the process
        raise KeyboardInterrupt()
