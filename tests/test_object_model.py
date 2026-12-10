"""Tests for the version-tolerant object model view.

The fixtures follow the object model of the supported firmware range
(RRF 3.5.4 to 3.7.x), see https://github.com/Duet3D/ObjectModel.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from simplyprint_ws_client.core.state import FilamentSensorEnum, PrinterStatus

from .context import DuetPrinter, RepRapFirmware, VirtualClient, VirtualConfig
from meltingplot.duet_simplyprint_connector.duet.object_model import (
    Board,
    BuildObject,
    DuetState,
    FilamentMonitor,
    Heater,
    HeaterState,
    MeshGrid,
    MessageBox,
    ObjectModel,
    PercentRange,
    UNIQUE_ID_KEY,
    parse_unique_id,
)

HEATERS = [
    {'current': 60.0, 'active': 65.0, 'standby': 40.0, 'state': 'active'},
    {'current': 200.0, 'active': 210.0, 'standby': 150.0, 'state': 'active'},
]

# RRF 3.5 and 3.6 report the bed heaters in heat.bedHeaters.
HEAT_RRF_3_5 = {'bedHeaters': [0, -1, -1, -1], 'chamberHeaters': [-1, -1, -1, -1], 'heaters': HEATERS}

# RRF 3.7 reports heat.bedHeaterMapping; heat.bedHeaters is obsolete and only sent with the 'o' flag.
HEAT_RRF_3_7 = {'bedHeaterMapping': [[0]], 'chamberHeaterMapping': [], 'heaters': HEATERS}


# --- status ---


@pytest.mark.parametrize('status', [state.value for state in DuetState])
def test_status_known(status):
    """Every status of the supported firmware range is recognised."""
    assert ObjectModel({'state': {'status': status}}).status == DuetState(status)


def test_status_held_rrf_3_7_1():
    """RRF 3.7.1 reports a feed hold as 'held'."""
    assert ObjectModel({'state': {'status': 'held'}}).status is DuetState.held


@pytest.mark.parametrize('raw', [None, {}, {'state': {}}, {'state': None}, {'state': {'status': 'somethingNew'}}])
def test_status_missing_or_unknown(raw):
    """A missing or unknown status is None instead of an exception."""
    assert ObjectModel(raw).status is None


# --- board and network ---


def test_board():
    """The main board's identity is read from boards[0]."""
    board = ObjectModel({
        'boards': [{
            'uniqueId': 'ABC',
            'firmwareName': 'RepRapFirmware',
            'firmwareVersion': '3.7.1',
        }],
    }).board
    assert board == Board(unique_id='ABC', firmware_name='RepRapFirmware', firmware_version='3.7.1')


def test_board_without_verbose_fields():
    """RRF 3.7 reports boards[].uniqueId only in verbose queries."""
    board = ObjectModel({'boards': [{'firmwareName': 'RepRapFirmware', 'firmwareVersion': '3.7.1'}]}).board
    assert board.unique_id is None
    assert board.firmware_version == '3.7.1'


def test_network_name():
    """The machine name is read from network.name."""
    assert ObjectModel({'network': {'name': 'My Printer'}}).network_name == 'My Printer'
    assert ObjectModel({}).network_name is None


# --- heaters ---


@pytest.mark.parametrize('heat', [HEAT_RRF_3_5, HEAT_RRF_3_7], ids=['rrf-3.5', 'rrf-3.7'])
def test_bed_heater(heat):
    """The bed heater is found with and without the obsolete heat.bedHeaters."""
    model = ObjectModel({'heat': heat})
    assert model.bed_heater_number == 0
    assert model.bed_heater.current == 60.0


def test_bed_heater_mapping_preferred():
    """heat.bedHeaterMapping wins when the obsolete field is reported as well (DSF, 'o' flag)."""
    model = ObjectModel({'heat': {'bedHeaters': [0], 'bedHeaterMapping': [[1]], 'heaters': HEATERS}})
    assert model.bed_heater_number == 1


@pytest.mark.parametrize(
    'heat',
    [
        {'bedHeaters': [-1, -1], 'heaters': HEATERS},
        {'bedHeaterMapping': [], 'heaters': HEATERS},
        {'bedHeaterMapping': [[]], 'heaters': HEATERS},
        {'heaters': HEATERS},
    ],
)
def test_no_bed_heater(heat):
    """A printer without bed heater has none, -1 must not select the last heater."""
    model = ObjectModel({'heat': heat})
    assert model.bed_heater_number is None
    assert model.bed_heater is None


def test_tool_heater():
    """The tool heater is the first heater of the tool."""
    model = ObjectModel({'heat': HEAT_RRF_3_7, 'tools': [{'heaters': [1]}, {'heaters': []}]})
    assert model.tool_heater(0).current == 200.0
    assert model.tool_heater(1) is None
    assert model.tool_heater(2) is None


def test_heaters_keep_numbering_with_gaps():
    """Unconfigured heaters (null) keep the numbering of the others."""
    heaters = ObjectModel({'heat': {'heaters': [None, {'state': 'fault'}]}}).heaters
    assert heaters[0] is None
    assert heaters[1].is_fault


@pytest.mark.parametrize(
    'state,target',
    [
        ('off', 0.0),
        ('offline', 0.0),
        ('standby', 150.0),
        ('active', 210.0),
        ('tuning', 210.0),
        ('fault', 210.0),
        ('somethingNew', 0.0),
    ],
)
def test_heater_target(state, target):
    """The target depends on the heater state."""
    heater = Heater.parse({'current': 25.0, 'active': 210.0, 'standby': 150.0, 'state': state})
    assert heater.target == target


def test_heater_state_enum():
    """Heater states are parsed into HeaterState."""
    assert Heater.parse({'state': 'fault'}).state is HeaterState.fault
    assert Heater.parse(None) is None


# --- filament monitors ---


def test_filament_monitor_enable_mode():
    """enableMode > 0 enables a monitor (RRF 3.5+)."""
    monitors = ObjectModel({
        'sensors': {
            'filamentMonitors': [
                {'enableMode': 0, 'status': 'ok'},
                {'enableMode': 1, 'status': 'noFilament'},
                {'enableMode': 2, 'status': 'ok'},
            ],
        },
    }).filament_monitors
    assert [monitor.enabled for monitor in monitors] == [False, True, True]
    assert [monitor.is_ok for monitor in monitors] == [True, False, True]


def test_filament_monitor_obsolete_enabled():
    """The obsolete 'enabled' flag is used if enableMode is absent."""
    assert FilamentMonitor.parse({'enabled': True}).enabled is True
    assert FilamentMonitor.parse({'enabled': False}).enabled is False
    assert FilamentMonitor.parse({'status': 'ok'}).enabled is False


def test_filament_monitor_skips_null_entries():
    """Extruders without monitor are skipped."""
    monitors = ObjectModel({'sensors': {'filamentMonitors': [None, {'enableMode': 1}]}}).filament_monitors
    assert len(monitors) == 1


def test_filament_monitor_calibration():
    """Calibrated and configured percentages of laser/magnetic/pulsed monitors."""
    monitor = FilamentMonitor.parse({
        'enableMode': 1,
        'status': 'ok',
        'calibrated': {'percentMin': 50, 'percentMax': 150, 'totalDistance': 100},
        'configured': {'percentMin': 80, 'percentMax': 120},
    })
    assert monitor.calibrated == PercentRange(percent_min=50, percent_max=150)
    assert monitor.configured == PercentRange(percent_min=80, percent_max=120)
    assert FilamentMonitor.parse({'calibrated': None}).calibrated is None


# --- message box ---


def test_message_box():
    """An open M291 message box is parsed."""
    box = ObjectModel({
        'state': {
            'messageBox': {
                'mode': 4,
                'title': 'T',
                'message': 'M',
                'seq': 7,
                'choices': ['a', 'b'],
                'default': 1,
                'axisControls': 0,
                'cancelButton': False,
                'timeout': 0,
            },
        },
    }).message_box
    assert box == MessageBox(mode=4, title='T', message='M', seq=7, choices=('a', 'b'), default=1)


def test_no_message_box():
    """No message box is open."""
    assert ObjectModel({'state': {'messageBox': None}}).message_box is None
    assert ObjectModel({}).message_box is None


def test_message_box_without_seq():
    """A message box without sequence number has seq None."""
    assert MessageBox.parse({'mode': 2, 'title': None, 'message': 'M'}) == MessageBox(mode=2, message='M')


# --- job ---


def test_job():
    """The job fields used for SimplyPrint job info."""
    job = ObjectModel({
        'job': {
            'file': {'fileName': '0:/gcodes/a.gcode', 'filament': [100.0, 50.0]},
            'rawExtrusion': 30.0,
            'duration': 12,
            'layer': 3,
            'timesLeft': {'filament': None, 'slicer': 100, 'file': 200, 'toPause': None},
            'build': {
                'currentObject': 1,
                'objects': [
                    {'name': 'a', 'cancelled': True, 'x': [0, 10], 'y': [5, 15]},
                    None,
                    {'name': 'c', 'cancelled': False, 'x': [None, None], 'y': [None, None]},
                ],
            },
        },
    }).job
    assert job.file_name == '0:/gcodes/a.gcode'
    assert job.filament_required == (100.0, 50.0)
    assert job.raw_extrusion == 30.0
    assert job.duration == 12
    assert job.layer == 3
    assert job.times_left.filament is None
    assert job.times_left.slicer == 100
    assert job.current_object == 1
    assert job.objects == (
        BuildObject(name='a', cancelled=True, bounds=(0, 5, 10, 15)),
        None,
        BuildObject(name='c', cancelled=False, bounds=None),
    )
    assert job.skipped_objects == [0]


@pytest.mark.parametrize('file_name', [None, ''])
def test_job_without_file(file_name):
    """No file is processed."""
    job = ObjectModel({'job': {'file': {'fileName': file_name}, 'build': None, 'duration': None}}).job
    assert job.file_name is None
    assert job.objects == ()
    assert job.current_object is None
    assert job.duration is None


# --- mesh compensation ---


def test_mesh_rectangular():
    """A rectangular grid reports radius -1."""
    model = ObjectModel({
        'move': {
            'compensation': {
                'file': '0:/sys/heightmap.csv',
                'liveGrid': {
                    'axes': ['X', 'Y'],
                    'mins': [0, 5],
                    'maxs': [200, 210],
                    'radius': -1,
                    'spacings': [20, 20],
                },
            },
        },
    })
    assert model.mesh_file == '0:/sys/heightmap.csv'
    assert model.mesh_grid == MeshGrid(x_min=0, x_max=200, y_min=5, y_max=210, radius=-1)
    assert not model.mesh_grid.is_circular


def test_mesh_axes_order():
    """The grid limits follow the grid's axes."""
    grid = MeshGrid.parse({'axes': ['Y', 'X'], 'mins': [5, 0], 'maxs': [210, 200], 'radius': 100})
    assert (grid.x_min, grid.x_max, grid.y_min, grid.y_max) == (0, 200, 5, 210)
    assert grid.is_circular


def test_no_mesh():
    """No height map loaded."""
    model = ObjectModel({'move': {'compensation': {'file': None, 'liveGrid': None}}})
    assert model.mesh_file is None
    assert model.mesh_grid is None


# --- robustness ---


@pytest.mark.parametrize(
    'raw',
    [
        None,
        {},
        {'heat': None, 'tools': None, 'sensors': None, 'state': None, 'job': None, 'move': None, 'boards': None},
        {'heat': [], 'tools': {}, 'sensors': 'x', 'state': 1, 'job': [], 'move': 'x', 'boards': {}},
        {'heat': {'heaters': {}, 'bedHeaterMapping': 'x'}, 'job': {'build': {'objects': {}}}},
    ],
)
def test_malformed_object_model_does_not_raise(raw):
    """Partial or unexpected data yields empty values instead of exceptions."""
    model = ObjectModel(raw)
    assert model.status is None
    assert model.board == Board()
    assert model.heaters == []
    assert model.bed_heater is None
    assert model.tool_heater(0) is None
    assert model.filament_monitors == []
    assert model.message_box is None
    assert model.job.file_name is None
    assert model.mesh_grid is None


# --- DuetPrinter reads through the object model ---


def test_duet_printer_state_held():
    """A feed hold (RRF 3.7.1) is a known state."""
    assert DuetPrinter(om={'state': {'status': 'held'}}).state is DuetState.held


def test_duet_printer_state_unknown_status():
    """A status unknown to the connector must not raise."""
    assert DuetPrinter(om={'state': {'status': 'somethingNew'}}).state is DuetState.disconnected


@pytest.mark.asyncio
async def test_track_state_with_unknown_new_status():
    """An unknown new status is reported as disconnected instead of raising."""
    duet_printer = DuetPrinter(om={'state': {'status': 'somethingNew'}})
    duet_printer.events = MagicMock()

    await duet_printer._track_state({'state': {'status': 'idle'}})

    duet_printer.events.emit.assert_called_once()


@pytest.mark.asyncio
async def test_heightmap():
    """The height map is downloaded from the loaded file and the grid limits are reported."""
    duet_printer = DuetPrinter(
        om={
            'move': {
                'compensation': {
                    'file': '0:/sys/heightmap.csv',
                    'liveGrid': {'axes': ['X', 'Y'], 'mins': [0, 5], 'maxs': [20, 25], 'radius': -1},
                },
            },
        },
    )
    csv = b'RepRapFirmware height map\nxmin,xmax\n0,20\n0.1, 0.2\n-0.1, 0.0\n'

    async def download(filepath, **kwargs):
        assert filepath == '0:/sys/heightmap.csv'
        yield csv

    duet_printer.api = MagicMock()
    duet_printer.api.download = download

    bed = await duet_printer.heightmap()

    assert bed['type'] == 'rectangular'
    assert (bed['x_min'], bed['x_max'], bed['y_min'], bed['y_max']) == (0, 20, 5, 25)
    assert bed['mesh_data'] == [[0.1, 0.2], [-0.1, 0.0]]
    assert (bed['z_min'], bed['z_max']) == (-0.1, 0.2)


@pytest.mark.asyncio
async def test_heightmap_without_mesh():
    """Without a loaded height map there is nothing to download."""
    with pytest.raises(ValueError):
        await DuetPrinter(om={'move': {'compensation': {'file': None}}}).heightmap()


@pytest.mark.asyncio
async def test_full_status_is_not_fetched_verbose():
    """The model is read without the verbose flag; the unique ID is queried on its own."""
    api = RepRapFirmware()
    responses = {
        '': {'boards': [], 'state': {}},
        'boards': [{'firmwareVersion': '3.7.1'}],
        'state': {'status': 'idle'},
    }
    api.rr_model = AsyncMock(side_effect=lambda **kwargs: {'result': responses[kwargs['key']], 'next': 0})

    await DuetPrinter(api=api)._fetch_full_status()

    assert api.rr_model.call_count == 3
    assert not any(call.kwargs['verbose'] for call in api.rr_model.call_args_list)


@pytest.mark.parametrize(
    'result,expected',
    [
        ('ABC', 'ABC'),  # RRF, DSF up to 3.6
        ([{'uniqueId': 'ABC'}, None], 'ABC'),  # DSF 3.7 answers with the boards array
        ({'uniqueId': 'ABC'}, 'ABC'),
        (None, None),  # RRF 3.7 without the verbose flag
        ([], None),
        ([None], None),
        ([{}], None),
        ('', None),
    ],
)
def test_parse_unique_id(result, expected):
    """The unique ID is found in the answers of RRF and of every DSF version."""
    assert parse_unique_id(result) == expected


@pytest.mark.asyncio
async def test_board_unique_id_queries_only_this_field_verbose():
    """Only boards[0].uniqueId is requested with the verbose flag."""
    api = RepRapFirmware()
    api.rr_model = AsyncMock(return_value={'key': UNIQUE_ID_KEY, 'flags': 'vd99', 'result': 'ABC'})

    assert await api.board_unique_id() == 'ABC'

    api.rr_model.assert_awaited_once_with(key='boards[0].uniqueId', verbose=True)


@pytest.mark.asyncio
async def test_board_unique_id_flags_sent():
    """The request carries the key and the 'v' flag."""
    api = RepRapFirmware(address='http://duet')
    response = MagicMock()
    response.json = AsyncMock(return_value={'result': 'ABC'})
    request = MagicMock()
    request.return_value.__aenter__ = AsyncMock(return_value=response)
    request.return_value.__aexit__ = AsyncMock(return_value=False)

    with patch.object(api, '_ensure_session', AsyncMock()), patch.object(api, '_request', request):
        assert await api.board_unique_id() == 'ABC'

    params = request.call_args.kwargs['params']
    assert params['key'] == 'boards[0].uniqueId'
    assert 'v' in params['flags']


@pytest.mark.asyncio
async def test_fetch_unique_id_rrf():
    """In standalone mode the unique ID is queried explicitly."""
    api = RepRapFirmware()
    api.board_unique_id = AsyncMock(return_value='ABC')
    duet_printer = DuetPrinter(api=api, om={'boards': [{'firmwareVersion': '3.7.1'}]})

    assert await duet_printer._fetch_unique_id() == 'ABC'


@pytest.mark.asyncio
async def test_fetch_unique_id_sbc():
    """DSF's full model carries the verbose fields, no extra query is needed."""
    api = MagicMock()
    duet_printer = DuetPrinter(api=api, sbc=True, om={'boards': [{'uniqueId': 'ABC'}]})

    assert await duet_printer._fetch_unique_id() == 'ABC'
    api.board_unique_id.assert_not_called()


@pytest.mark.asyncio
async def test_connect_sets_unique_id_before_connect_event():
    """The connect event handlers can rely on DuetPrinter.unique_id."""
    api = RepRapFirmware()
    api.connect = AsyncMock(return_value={'err': 0})
    api.rr_model = AsyncMock(return_value={'result': {}, 'next': 0})
    api.board_unique_id = AsyncMock(return_value='ABC')
    duet_printer = DuetPrinter(api=api)
    seen = []
    duet_printer.events.on('connect', lambda: seen.append(duet_printer.unique_id))

    with patch.object(DuetPrinter, '_try_socket_connection', AsyncMock(return_value=False)):
        await duet_printer.connect()

    assert duet_printer.unique_id == 'ABC'
    assert seen == ['ABC']


# --- VirtualClient with the object model of different firmware versions ---


@pytest.fixture
def virtual_client():
    """Return a VirtualClient instance."""
    config = VirtualConfig(
        id='virtual',
        token='token',
        unique_id='object_model_test',
        duet_uri='http://example.com',
        duet_password='password',
        duet_unique_id='unique_id',
    )
    with patch.object(VirtualClient, 'initialize_camera_mixin'):
        client = VirtualClient(config=config)
    client.logger = MagicMock()
    # Keep the real config: the client's cached logger name reads printer.config.unique_id.
    client.printer = MagicMock()
    client.printer.config = config
    client.printer.tools = [MagicMock()]
    client.duet = MagicMock()
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize('heat', [HEAT_RRF_3_5, HEAT_RRF_3_7], ids=['rrf-3.5', 'rrf-3.7'])
async def test_update_temperatures_across_versions(virtual_client, heat):
    """Bed and tool temperatures are reported for RRF 3.5 to 3.7."""
    virtual_client.duet.model = ObjectModel({'heat': heat, 'tools': [{'heaters': [1]}]})

    await virtual_client._update_temperatures()

    assert virtual_client.printer.bed.temperature.actual == 60.0
    assert virtual_client.printer.bed.temperature.target == 65.0
    assert virtual_client.printer.tools[0].temperature.actual == 200.0
    assert virtual_client.printer.tools[0].temperature.target == 210.0


@pytest.mark.asyncio
async def test_update_temperatures_without_bed_heater(virtual_client):
    """A printer without bed heater reports 0 for the bed, not the last heater."""
    virtual_client.duet.model = ObjectModel({
        'heat': {'bedHeaters': [-1], 'heaters': HEATERS},
        'tools': [{'heaters': [1]}],
    })

    await virtual_client._update_temperatures()

    assert virtual_client.printer.bed.temperature.actual == 0.0
    assert virtual_client.printer.bed.temperature.target == 0.0
    assert virtual_client.printer.tools[0].temperature.actual == 200.0


@pytest.mark.asyncio
async def test_update_temperatures_tool_in_standby(virtual_client):
    """A tool in standby reports its standby temperature as target."""
    heaters = [HEATERS[0], dict(HEATERS[1], state='standby')]
    virtual_client.duet.model = ObjectModel({
        'heat': {'bedHeaterMapping': [[0]], 'heaters': heaters},
        'tools': [{'heaters': [1]}],
    })

    await virtual_client._update_temperatures()

    assert virtual_client.printer.tools[0].temperature.target == 150.0


@pytest.mark.asyncio
async def test_update_printer_status_held_while_printing(virtual_client):
    """A feed hold during a print is reported as paused."""
    virtual_client.printer.status = PrinterStatus.PRINTING
    virtual_client.duet.model = ObjectModel({
        'state': {'status': 'held'},
        'job': {'file': {'fileName': '0:/gcodes/a.gcode'}},
    })

    await virtual_client._update_printer_status()

    assert virtual_client.printer.status == PrinterStatus.PAUSED


@pytest.mark.asyncio
async def test_is_printing_while_job_file_is_loaded(virtual_client):
    """A loaded job file (job.file.fileName) counts as printing."""
    virtual_client.printer.status = PrinterStatus.OPERATIONAL
    virtual_client.duet.model = ObjectModel({'job': {'file': {'fileName': '0:/gcodes/a.gcode'}}})
    assert await virtual_client._is_printing() is True

    virtual_client.duet.model = ObjectModel({'job': {'file': {'fileName': None}}})
    assert await virtual_client._is_printing() is False


@pytest.mark.asyncio
async def test_set_duet_unique_id_missing(virtual_client):
    """A missing unique ID is not stored."""
    virtual_client.config.duet_unique_id = None
    virtual_client.event_bus = AsyncMock()

    await virtual_client._set_duet_unique_id(None)

    assert virtual_client.config.duet_unique_id is None
    virtual_client.event_bus.emit.assert_not_awaited()


@pytest.mark.asyncio
async def test_filament_sensor_obsolete_enabled_flag(virtual_client):
    """A monitor reported with the obsolete 'enabled' flag is still evaluated."""
    virtual_client.duet.model = ObjectModel({
        'sensors': {'filamentMonitors': [{'enabled': True, 'status': 'noFilament'}]},
    })

    await virtual_client._update_filament_sensor()

    assert virtual_client.printer.filament_sensor.state == FilamentSensorEnum.RUNOUT


@pytest.mark.asyncio
async def test_mesh_compensation_status_sends_on_new_file(virtual_client):
    """Mesh data is sent when a new height map is loaded."""
    virtual_client._background_task = set()
    virtual_client.event_loop = asyncio.get_running_loop()
    virtual_client._send_mesh_data = AsyncMock()
    virtual_client.duet.model = ObjectModel({'move': {'compensation': {'file': '0:/sys/heightmap.csv'}}})

    task = await virtual_client._mesh_compensation_status(old_model=ObjectModel({}))
    await task

    virtual_client._send_mesh_data.assert_awaited_once()

    virtual_client._send_mesh_data.reset_mock()
    task = await virtual_client._mesh_compensation_status(old_model=virtual_client.duet.model)
    await task

    virtual_client._send_mesh_data.assert_not_awaited()
