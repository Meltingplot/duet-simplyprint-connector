"""Version-tolerant view of the RepRapFirmware object model.

The connector supports RepRapFirmware 3.5.4 up to the latest 3.7 release,
standalone and on an SBC (DSF). The object model changes between these
releases, see https://github.com/Duet3D/ObjectModel. This module is the only
place that knows the object model's key names and their history: the rest of
the connector reads the printer through :class:`ObjectModel` and the value
objects it returns, so a firmware change only has to be handled here.

Fields are detected by their presence, not by the firmware version, because
the same firmware version can deliver either form:

* ``rr_model`` and ``M409`` report only the first level of the model for an
  empty key, and fields flagged verbose or obsolete only with the flags ``v``
  and ``o``. DSF behaves the same since 3.7.
* DSF's ``/machine/model`` and the DCS socket serialize the complete model,
  verbose and obsolete fields included.

Changes handled here:

* ``heat.bedHeaters`` is obsolete since 3.7.0 and therefore missing from our
  queries; ``heat.bedHeaterMapping`` lists the heaters of each bed instead.
* ``state.status`` can be ``held`` (feed hold) since 3.7.1.
* ``sensors.filamentMonitors[].enabled`` is obsolete since 3.5.0 in favour
  of ``enableMode``.
* ``boards[].uniqueId`` is a verbose field since 3.7.0. Query it on its own
  with :data:`UNIQUE_ID_KEY` and the ``v`` flag instead of reading the whole
  model verbose, see :func:`parse_unique_id`.
* ``job.file.fileName`` is ``null`` or empty while no file is processed.
* ``job.build.objects[].x`` and ``.y`` are ``[null, null]`` until the
  bounds of an object are known.
* Entries of collections (heaters, filament monitors, build objects) may be
  ``null`` in partial updates.

Values that are missing or have an unexpected type are returned as ``None``
(or an empty collection), never raised as ``KeyError`` or ``TypeError``.
"""

from dataclasses import dataclass, field
from enum import auto
from typing import Any, List, Optional, Tuple

from strenum import CamelCaseStrEnum, StrEnum


class DuetState(CamelCaseStrEnum):
    """Machine status (``state.status``)."""

    disconnected = auto()
    starting = auto()
    updating = auto()
    off = auto()
    halted = auto()
    held = auto()  # feed hold, since RRF 3.7.1
    pausing = auto()
    paused = auto()
    resuming = auto()
    cancelling = auto()
    processing = auto()
    simulating = auto()
    busy = auto()
    changing_tool = auto()
    idle = auto()


class HeaterState(StrEnum):
    """Heater state (``heat.heaters[].state``)."""

    off = auto()
    standby = auto()
    active = auto()
    fault = auto()
    tuning = auto()
    offline = auto()


FILAMENT_MONITOR_STATUS_OK = 'ok'

UNIQUE_ID_KEY = 'boards[0].uniqueId'
"""Key of the main board's unique ID for ``rr_model`` and ``M409``; needs the ``v`` flag since RRF 3.7.0."""


def _dig(data: Any, *path: Any) -> Any:
    """Return the value at ``path`` or ``None`` if a step is missing or of the wrong type."""
    for key in path:
        if isinstance(key, int):
            if not isinstance(data, list) or not 0 <= key < len(data):
                return None
            data = data[key]
        elif isinstance(data, dict):
            data = data.get(key)
        else:
            return None
    return data


def _list(value: Any) -> list:
    """Return ``value`` if it is a list, else an empty list."""
    return value if isinstance(value, list) else []


def _number(value: Any) -> Optional[float]:
    """Return ``value`` if it is a number, else ``None``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _index(value: Any) -> Optional[int]:
    """Return ``value`` if it is a valid index; RRF uses -1 for none."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _text(value: Any) -> Optional[str]:
    """Return ``value`` if it is a non-empty string, else ``None``."""
    if not isinstance(value, str) or not value:
        return None
    return value


def _enum(enum_type, value: Any):
    """Return ``value`` as a member of ``enum_type`` or ``None`` if it is unknown."""
    try:
        return enum_type(value)
    except ValueError:
        return None


def parse_unique_id(result: Any) -> Optional[str]:
    """Return the unique ID from the result of a query of :data:`UNIQUE_ID_KEY`.

    RRF answers with the value itself, and so does DSF up to 3.6, which hands
    the query to RRF. DSF 3.7 descends into objects only, not into arrays, and
    answers with the boards array instead, holding the queried field of board 0.
    """
    if isinstance(result, list):
        result = _dig(result, 0)
    if isinstance(result, dict):
        result = result.get('uniqueId')
    return _text(result)


@dataclass(frozen=True)
class Board:
    """Main board (``boards[0]``)."""

    unique_id: Optional[str] = None
    """Only present if the model was read verbose, as DSF's full model is; see :data:`UNIQUE_ID_KEY`."""
    firmware_name: Optional[str] = None
    firmware_version: Optional[str] = None

    @classmethod
    def parse(cls, data: Any) -> 'Board':
        """Create from a ``boards[]`` entry."""
        return cls(
            unique_id=_text(_dig(data, 'uniqueId')),
            firmware_name=_text(_dig(data, 'firmwareName')),
            firmware_version=_text(_dig(data, 'firmwareVersion')),
        )


@dataclass(frozen=True)
class Heater:
    """Heater (``heat.heaters[]``)."""

    current: Optional[float] = None
    active: float = 0.0
    standby: float = 0.0
    state: Optional[HeaterState] = None

    @classmethod
    def parse(cls, data: Any) -> Optional['Heater']:
        """Create from a ``heat.heaters[]`` entry, ``None`` for an empty slot."""
        if not isinstance(data, dict):
            return None
        return cls(
            current=_number(data.get('current')),
            active=_number(data.get('active')) or 0.0,
            standby=_number(data.get('standby')) or 0.0,
            state=_enum(HeaterState, data.get('state')),
        )

    @property
    def target(self) -> float:
        """Temperature the heater is heading for, 0 if it is not heating."""
        if self.state in (None, HeaterState.off, HeaterState.offline):
            return 0.0
        if self.state == HeaterState.standby:
            return self.standby
        return self.active

    @property
    def is_fault(self) -> bool:
        """Whether the heater is in fault state."""
        return self.state == HeaterState.fault


@dataclass(frozen=True)
class PercentRange:
    """Minimum and maximum percentage of a filament monitor."""

    percent_min: float = 0.0
    percent_max: float = 0.0

    @classmethod
    def parse(cls, data: Any) -> Optional['PercentRange']:
        """Create from a ``calibrated`` or ``configured`` object, ``None`` if absent."""
        if not isinstance(data, dict) or not data:
            return None
        return cls(
            percent_min=_number(data.get('percentMin')) or 0.0,
            percent_max=_number(data.get('percentMax')) or 0.0,
        )


@dataclass(frozen=True)
class FilamentMonitor:
    """Filament monitor (``sensors.filamentMonitors[]``)."""

    enabled: bool = False
    status: Optional[str] = None
    calibrated: Optional[PercentRange] = None
    configured: Optional[PercentRange] = None

    @classmethod
    def parse(cls, data: Any) -> Optional['FilamentMonitor']:
        """Create from a ``sensors.filamentMonitors[]`` entry, ``None`` for an empty slot."""
        if not isinstance(data, dict):
            return None
        enable_mode = data.get('enableMode')
        if isinstance(enable_mode, int) and not isinstance(enable_mode, bool):
            enabled = enable_mode > 0
        else:
            # Obsolete since RRF 3.5.0, only reported on request.
            enabled = data.get('enabled') is True
        return cls(
            enabled=enabled,
            status=_text(data.get('status')),
            calibrated=PercentRange.parse(data.get('calibrated')),
            configured=PercentRange.parse(data.get('configured')),
        )

    @property
    def is_ok(self) -> bool:
        """Whether the monitor reports no problem."""
        return self.status == FILAMENT_MONITOR_STATUS_OK


@dataclass(frozen=True)
class MessageBox:
    """Message box opened by M291 (``state.messageBox``)."""

    mode: int = 0
    title: str = ''
    message: str = ''
    seq: Optional[int] = None
    choices: Optional[Tuple[str, ...]] = None
    default: Any = None

    @classmethod
    def parse(cls, data: Any) -> Optional['MessageBox']:
        """Create from ``state.messageBox``, ``None`` if no message box is open."""
        if not isinstance(data, dict):
            return None
        mode = data.get('mode')
        seq = data.get('seq')
        choices = data.get('choices')
        default = data.get('default')
        return cls(
            mode=mode if isinstance(mode, int) else 0,
            title=data.get('title') or '',
            message=data.get('message') or '',
            seq=seq if isinstance(seq, int) and not isinstance(seq, bool) else None,
            choices=tuple(choices) if isinstance(choices, list) else None,
            default=default if isinstance(default, (int, float, str)) else None,
        )


@dataclass(frozen=True)
class BuildObject:
    """Object of the current print (``job.build.objects[]``)."""

    name: Optional[str] = None
    cancelled: bool = False
    bounds: Optional[Tuple[float, float, float, float]] = None
    """``(x_min, y_min, x_max, y_max)``, ``None`` while RRF does not know them."""

    @classmethod
    def parse(cls, data: Any) -> Optional['BuildObject']:
        """Create from a ``job.build.objects[]`` entry, ``None`` for an empty slot."""
        if not isinstance(data, dict):
            return None
        x_min, x_max = _number(_dig(data, 'x', 0)), _number(_dig(data, 'x', 1))
        y_min, y_max = _number(_dig(data, 'y', 0)), _number(_dig(data, 'y', 1))
        bounds = (x_min, y_min, x_max, y_max)
        return cls(
            name=_text(data.get('name')),
            cancelled=data.get('cancelled') is True,
            bounds=None if None in bounds else bounds,
        )


@dataclass(frozen=True)
class TimesLeft:
    """Estimated remaining print times in seconds (``job.timesLeft``)."""

    filament: Optional[float] = None
    slicer: Optional[float] = None
    file: Optional[float] = None


@dataclass(frozen=True)
class Job:
    """Current print job (``job``)."""

    file_name: Optional[str] = None
    """Path of the file being processed, ``None`` if there is none."""
    filament_required: Tuple[float, ...] = ()
    raw_extrusion: Optional[float] = None
    duration: Optional[float] = None
    layer: Optional[int] = None
    times_left: TimesLeft = field(default_factory=TimesLeft)
    current_object: Optional[int] = None
    objects: Tuple[Optional[BuildObject], ...] = ()
    """Build objects by index, ``None`` where an entry is unknown."""

    @classmethod
    def parse(cls, data: Any) -> 'Job':
        """Create from ``job``."""
        filament = (_number(value) for value in _list(_dig(data, 'file', 'filament')))
        return cls(
            file_name=_text(_dig(data, 'file', 'fileName')),
            filament_required=tuple(value for value in filament if value is not None),
            raw_extrusion=_number(_dig(data, 'rawExtrusion')),
            duration=_number(_dig(data, 'duration')),
            layer=_index(_dig(data, 'layer')),
            times_left=TimesLeft(
                filament=_number(_dig(data, 'timesLeft', 'filament')),
                slicer=_number(_dig(data, 'timesLeft', 'slicer')),
                file=_number(_dig(data, 'timesLeft', 'file')),
            ),
            current_object=_index(_dig(data, 'build', 'currentObject')),
            objects=tuple(BuildObject.parse(obj) for obj in _list(_dig(data, 'build', 'objects'))),
        )

    @property
    def skipped_objects(self) -> List[int]:
        """Indices of the cancelled build objects."""
        return [index for index, obj in enumerate(self.objects) if obj is not None and obj.cancelled]


@dataclass(frozen=True)
class MeshGrid:
    """Probe grid of the loaded height map (``move.compensation.liveGrid``)."""

    x_min: float
    x_max: float
    y_min: float
    y_max: float
    radius: Optional[float] = None
    """Probing radius of a circular grid; RRF reports -1 for a rectangular one."""

    @classmethod
    def parse(cls, data: Any) -> Optional['MeshGrid']:
        """Create from ``move.compensation.liveGrid``, ``None`` if no height map is loaded."""
        if not isinstance(data, dict):
            return None
        axes = _list(data.get('axes'))
        x = axes.index('X') if 'X' in axes else 0
        y = axes.index('Y') if 'Y' in axes else 1
        limits = (
            _number(_dig(data, 'mins', x)),
            _number(_dig(data, 'maxs', x)),
            _number(_dig(data, 'mins', y)),
            _number(_dig(data, 'maxs', y)),
        )
        if None in limits:
            return None
        return cls(*limits, radius=_number(data.get('radius')))

    @property
    def is_circular(self) -> bool:
        """Whether the grid covers a circle (delta printers) rather than a rectangle."""
        return self.radius is not None and self.radius > 0


class ObjectModel:
    """Read-only view of an object model dictionary as fetched from the printer."""

    __slots__ = ('_raw', )

    def __init__(self, raw: Optional[dict] = None) -> None:
        """Wrap ``raw``; ``None`` stands for an object model that is not known yet."""
        self._raw = raw if isinstance(raw, dict) else {}

    @property
    def raw(self) -> dict:
        """The object model dictionary."""
        return self._raw

    @property
    def status(self) -> Optional[DuetState]:
        """Machine status, ``None`` if it is missing or unknown to the connector."""
        return _enum(DuetState, _dig(self._raw, 'state', 'status'))

    @property
    def atx_power(self) -> Optional[bool]:
        """Whether the ATX power supply is on, ``None`` if no ATX power port is configured (M80 C"port")."""
        value = _dig(self._raw, 'state', 'atxPower')
        return value if isinstance(value, bool) else None

    @property
    def board(self) -> Board:
        """The main board."""
        return Board.parse(_dig(self._raw, 'boards', 0))

    @property
    def network_name(self) -> Optional[str]:
        """Name of the machine as configured with M550."""
        return _text(_dig(self._raw, 'network', 'name'))

    @property
    def heaters(self) -> List[Optional[Heater]]:
        """Heaters by heater number, ``None`` where a heater is not configured or unknown."""
        return [Heater.parse(heater) for heater in _list(_dig(self._raw, 'heat', 'heaters'))]

    def heater(self, number: Optional[int]) -> Optional[Heater]:
        """Heater with the given number, ``None`` if there is none."""
        if _index(number) is None:
            return None
        return Heater.parse(_dig(self._raw, 'heat', 'heaters', number))

    @property
    def bed_heater_number(self) -> Optional[int]:
        """Number of the first heater of the first bed, ``None`` if there is no bed heater."""
        mapping = _dig(self._raw, 'heat', 'bedHeaterMapping')  # since RRF 3.7.0
        if isinstance(mapping, list):
            return _index(_dig(mapping, 0, 0))
        return _index(_dig(self._raw, 'heat', 'bedHeaters', 0))

    @property
    def bed_heater(self) -> Optional[Heater]:
        """First heater of the first bed."""
        return self.heater(self.bed_heater_number)

    def tool_heater(self, tool: int) -> Optional[Heater]:
        """First heater of the given tool."""
        return self.heater(_index(_dig(self._raw, 'tools', tool, 'heaters', 0)))

    @property
    def filament_monitors(self) -> List[FilamentMonitor]:
        """Configured filament monitors in extruder order."""
        monitors = (
            FilamentMonitor.parse(monitor) for monitor in _list(_dig(self._raw, 'sensors', 'filamentMonitors'))
        )
        return [monitor for monitor in monitors if monitor is not None]

    @property
    def message_box(self) -> Optional[MessageBox]:
        """Open message box, ``None`` if there is none."""
        return MessageBox.parse(_dig(self._raw, 'state', 'messageBox'))

    @property
    def job(self) -> Job:
        """Current print job."""
        return Job.parse(_dig(self._raw, 'job'))

    @property
    def mesh_file(self) -> Optional[str]:
        """Path of the loaded height map, ``None`` if mesh compensation is off."""
        return _text(_dig(self._raw, 'move', 'compensation', 'file'))

    @property
    def mesh_grid(self) -> Optional[MeshGrid]:
        """Probe grid of the loaded height map."""
        return MeshGrid.parse(_dig(self._raw, 'move', 'compensation', 'liveGrid'))
