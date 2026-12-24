import importlib
import logging
import math
import sys
import types
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

BACKEND_MODULE = "device_gateway.plugins.qubex.backend"
PLUGIN_MODULES = (
    "device_gateway.plugins.qubex",
    "device_gateway.plugins.qubex.compiler",
    BACKEND_MODULE,
)
LOGGER_NAME = BACKEND_MODULE
SHOT_INTERVAL = 123456
TOKEN = "super-secret-token"


def _build_qubex_stubs() -> dict[str, types.ModuleType]:
    """Build stub qubex modules used by the backend when qubex cannot be imported.

    qubex is an optional dependency and may fail to import on some platforms
    (e.g. scipy native extension load errors on macOS). The backend unit tests
    mock all qubex behavior, so lightweight stubs are sufficient.
    """

    class _Stub:
        def __init__(self, *args, **kwargs):
            pass

    class Quel3BackendController(_Stub):
        def set_quelware_pat_provider(self, provider):
            pass

    class PulseSchedule(_Stub):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def add(self, *args, **kwargs):
            pass

    attrs_by_name: dict[str, dict[str, object]] = {
        "qubex": {},
        "qubex.backend": {},
        "qubex.backend.quel3": {"Quel3BackendController": Quel3BackendController},
        "qubex.experiment": {"Experiment": type("Experiment", (_Stub,), {})},
        "qubex.measurement": {},
        "qubex.measurement.measurement_defaults": {"DEFAULT_SHOTS": 1024},
        "qubex.pulse": {
            "PulseSchedule": PulseSchedule,
            "Blank": type("Blank", (_Stub,), {}),
            "VirtualZ": type("VirtualZ", (_Stub,), {}),
        },
        "qubex.version": {"get_version": lambda: "stub"},
    }
    modules: dict[str, types.ModuleType] = {}
    for name, attrs in attrs_by_name.items():
        module = types.ModuleType(name)
        module.__dict__.update(attrs)
        module.__path__ = []  # mark as package so submodule imports resolve
        modules[name] = module
    for name, module in modules.items():
        parent, _, child = name.rpartition(".")
        if parent:
            setattr(modules[parent], child, module)
    return modules


_MISSING = object()


@pytest.fixture(scope="module")
def qubex_backend_module() -> Iterator[types.ModuleType]:
    """Import the qubex backend, stubbing qubex only if it cannot be imported.

    When stubbing, sys.modules (and the parent package attribute) are restored
    to their exact previous state afterwards so the fake modules never leak
    into other tests in the same session.
    """
    try:
        importlib.import_module("qubex.experiment")
    except ImportError:
        pass
    else:
        yield importlib.import_module(BACKEND_MODULE)
        return

    stubs = _build_qubex_stubs()
    names = (*stubs, *PLUGIN_MODULES)
    saved = {name: sys.modules.get(name, _MISSING) for name in names}
    plugins_pkg = importlib.import_module("device_gateway.plugins")
    saved_attr = getattr(plugins_pkg, "qubex", _MISSING)
    try:
        for name in PLUGIN_MODULES:
            sys.modules.pop(name, None)
        sys.modules.update(stubs)
        yield importlib.import_module(BACKEND_MODULE)
    finally:
        for name, previous in saved.items():
            if previous is _MISSING:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous  # type: ignore[assignment]
        if saved_attr is _MISSING:
            if hasattr(plugins_pkg, "qubex"):
                delattr(plugins_pkg, "qubex")
        else:
            setattr(plugins_pkg, "qubex", saved_attr)


@pytest.fixture
def QubexBackend(qubex_backend_module):
    return qubex_backend_module.QubexBackend


@pytest.fixture
def experiment_class(qubex_backend_module, mocker):
    mocker.patch(
        "device_gateway.core.base_backend.BaseBackend.load_device_topology",
        return_value=make_topology(),
    )
    return mocker.patch.object(qubex_backend_module, "Experiment")


@pytest.fixture
def experiment(experiment_class):
    return experiment_class.return_value


@pytest.fixture
def backend(QubexBackend, experiment):
    return QubexBackend("QPU", {}, make_plugin_config())


def make_topology():
    return {
        "qubits": [{"id": 0, "physical_id": 0}],
        "couplings": [],
    }


def make_plugin_config():
    return {
        "chip_id": "test-chip",
        "config_dir": "/config/{chip_id}",
        "params_dir": "/params/{chip_id}",
        "calib_note_path": "/calibration/{chip_id}/calib_note.json",
        "configuration_mode": "ge-ef-cr",
        "shot_interval": SHOT_INTERVAL,
    }


READOUT_PRE_MARGIN = 32.0
READOUT_DURATION = 384.0
READOUT_POST_MARGIN = 128.0
READOUT_TOTAL = READOUT_PRE_MARGIN + READOUT_DURATION + READOUT_POST_MARGIN


def set_readout(
    experiment,
    pre_margin: object = READOUT_PRE_MARGIN,
    duration: object = READOUT_DURATION,
    post_margin: object = READOUT_POST_MARGIN,
) -> None:
    experiment.readout_pre_margin = pre_margin
    experiment.readout_duration = duration
    experiment.readout_post_margin = post_margin


def find_record(caplog, prefix):
    matches = [
        r
        for r in caplog.records
        if r.name == LOGGER_NAME and r.getMessage().startswith(prefix)
    ]
    assert len(matches) == 1, [r.getMessage() for r in caplog.records]
    return matches[0]


class TestQubexBackend:
    def test_passes_new_settings_to_qubex(self, QubexBackend, experiment_class):
        QubexBackend("QPU", {}, make_plugin_config())

        experiment_class.assert_called_once_with(
            chip_id="test-chip",
            qubits=[0],
            config_dir="/config/test-chip",
            params_dir="/params/test-chip",
            calib_note_path="/calibration/test-chip/calib_note.json",
            configuration_mode="ge-ef-cr",
        )

    def test_execute_uses_n_shots_and_configured_shot_interval(
        self,
        QubexBackend,
        experiment,
    ):
        experiment.measure.return_value.get_counts.return_value = {"0": 10}
        backend = QubexBackend("QPU", {}, make_plugin_config())
        schedule = MagicMock()

        counts = backend._execute(schedule, shots=10)

        assert counts == {"0": 10}
        experiment.measure.assert_called_once_with(
            schedule,
            mode="single",
            n_shots=10,
            shot_interval=123456,
            reset_awg_and_capunits=True,
        )
        experiment.measure.return_value.get_counts.assert_called_once_with(targets=[])


class TestQubexBackendInitLogging:
    def test_logs_configuration_without_token(
        self,
        qubex_backend_module,
        QubexBackend,
        experiment,
        caplog,
    ):
        controller = MagicMock(spec=qubex_backend_module.Quel3BackendController)
        experiment.backend_controller = controller
        config = make_plugin_config()
        config["quelware_client_token"] = TOKEN

        with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
            QubexBackend("QPU", {}, config)

        # The token branch must actually be exercised.
        controller.set_quelware_pat_provider.assert_called_once()
        provider = controller.set_quelware_pat_provider.call_args.args[0]
        assert provider() == TOKEN

        record = find_record(caplog, "Qubex backend configured")
        message = record.getMessage()
        assert "chip_id=test-chip" in message
        assert "configuration_mode=ge-ef-cr" in message
        assert f"shot_interval_ns={SHOT_INTERVAL}" in message
        assert "num_qubits=1" in message
        assert record.chip_id == "test-chip"
        assert record.configuration_mode == "ge-ef-cr"
        assert record.shot_interval_ns == SHOT_INTERVAL
        assert record.num_qubits == 1
        for r in caplog.records:
            assert TOKEN not in r.getMessage()
            assert TOKEN not in repr(r.__dict__)

    def test_logs_readout_duration(self, QubexBackend, experiment, caplog):
        set_readout(experiment)

        with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
            QubexBackend("QPU", {}, make_plugin_config())

        record = find_record(caplog, "Qubex backend configured")
        assert "readout_duration_ns=544.000" in record.getMessage()
        assert record.readout_duration_ns == READOUT_TOTAL

    def test_logs_none_readout_duration_when_unavailable(
        self, QubexBackend, experiment, caplog
    ):
        # Experiment is a MagicMock, so readout attributes are non-numeric.
        with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
            QubexBackend("QPU", {}, make_plugin_config())

        record = find_record(caplog, "Qubex backend configured")
        assert "readout_duration_ns=None" in record.getMessage()
        assert record.readout_duration_ns is None


class TestReadoutDuration:
    def test_sums_margins_and_duration(self, backend, experiment):
        set_readout(experiment)

        result = backend._get_readout_duration_ns()

        assert result == 544.0
        assert isinstance(result, float)

    def test_accepts_ints(self, backend, experiment):
        set_readout(experiment, 32, 384, 128)

        result = backend._get_readout_duration_ns()

        assert result == 544.0
        assert isinstance(result, float)

    def test_accepts_zero_margins(self, backend, experiment):
        set_readout(experiment, 0.0, 384.0, 0)

        assert backend._get_readout_duration_ns() == 384.0

    @pytest.mark.parametrize(
        "name", ["readout_pre_margin", "readout_duration", "readout_post_margin"]
    )
    def test_missing_attribute_returns_none(self, backend, experiment, name):
        set_readout(experiment)
        delattr(experiment, name)

        assert backend._get_readout_duration_ns() is None

    def test_experiment_without_attributes_returns_none(self, backend):
        backend._experiment = object()

        assert backend._get_readout_duration_ns() is None

    def test_magicmock_attributes_return_none(self, backend):
        # The default experiment mock exposes MagicMock attributes.
        assert backend._get_readout_duration_ns() is None

    @pytest.mark.parametrize(
        "invalid",
        [True, False, math.nan, math.inf, -math.inf, -1.0, -1, "384", None],
    )
    @pytest.mark.parametrize("name", ["pre_margin", "duration", "post_margin"])
    def test_any_invalid_value_returns_none(self, backend, experiment, name, invalid):
        set_readout(experiment, **{name: invalid})

        assert backend._get_readout_duration_ns() is None


class TestExecutionTimeHelpers:
    def test_estimate_execution_time_sec(self, QubexBackend, experiment):
        config = make_plugin_config()
        config["shot_interval"] = 307200
        backend = QubexBackend("QPU", {}, config)

        result = backend._estimate_execution_time_sec(1000.0, 1024)

        assert result == pytest.approx((1000.0 + 307200.0) * 1024 * 1e-9)

    def test_estimate_execution_time_sec_does_not_add_readout(
        self, QubexBackend, experiment
    ):
        # pulse_duration_ns already includes readout; it must not be re-added.
        set_readout(experiment)
        config = make_plugin_config()
        config["shot_interval"] = 307200
        backend = QubexBackend("QPU", {}, config)

        result = backend._estimate_execution_time_sec(1000.0 + READOUT_TOTAL, 1024)

        assert result == pytest.approx(
            (1000.0 + READOUT_TOTAL + 307200.0) * 1024 * 1e-9
        )

    @pytest.mark.parametrize(
        ("duration", "expected"),
        [
            (1234.5, 1234.5),
            (2000, 2000.0),
            (True, None),
            (False, None),
            (math.nan, None),
            (math.inf, None),
            (-math.inf, None),
        ],
    )
    def test_get_pulse_duration_ns_numeric(self, backend, duration, expected):
        schedule = MagicMock()
        schedule.duration = duration

        result = backend._get_pulse_duration_ns(schedule)

        assert result == expected
        if expected is not None:
            assert isinstance(result, float)

    @pytest.mark.parametrize(
        ("duration", "expected"),
        [
            (1234.5, 1234.5 + READOUT_TOTAL),
            (2000, 2000.0 + READOUT_TOTAL),
            (0, READOUT_TOTAL),
            (True, None),
            (math.nan, None),
            (math.inf, None),
        ],
    )
    def test_get_pulse_duration_ns_includes_readout(
        self, backend, experiment, duration, expected
    ):
        set_readout(experiment)
        schedule = MagicMock()
        schedule.duration = duration

        result = backend._get_pulse_duration_ns(schedule)

        assert result == expected
        if expected is not None:
            assert isinstance(result, float)

    def test_get_pulse_duration_ns_non_numeric(self, backend):
        assert backend._get_pulse_duration_ns(MagicMock()) is None

    def test_get_pulse_duration_ns_missing_attribute(self, backend):
        assert backend._get_pulse_duration_ns(object()) is None  # type: ignore[arg-type]

    def test_get_pulse_duration_ns_non_numeric_with_readout(self, backend, experiment):
        set_readout(experiment)

        assert backend._get_pulse_duration_ns(MagicMock()) is None

    def test_get_pulse_duration_ns_missing_attribute_with_readout(
        self, backend, experiment
    ):
        set_readout(experiment)

        assert backend._get_pulse_duration_ns(object()) is None  # type: ignore[arg-type]


class TestExecuteLogging:
    def test_logs_start_and_finish(self, backend, experiment, caplog):
        experiment.measure.return_value.get_counts.return_value = {"0": 10}
        schedule = MagicMock()
        schedule.duration = 1000.0
        shots = 10
        expected_estimate = (1000.0 + SHOT_INTERVAL) * shots * 1e-9

        with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
            counts = backend._execute(schedule, shots=shots)

        assert counts == {"0": 10}

        start = find_record(caplog, "Executing quantum circuit")
        message = start.getMessage()
        assert "shots=10" in message
        assert "pulse_duration_ns=1000.000" in message
        assert f"shot_interval_ns={SHOT_INTERVAL:.3f}" in message
        assert f"estimated_execution_time_sec={expected_estimate:.6f}" in message
        assert start.shots == shots
        assert start.pulse_duration_ns == 1000.0
        assert start.shot_interval_ns == float(SHOT_INTERVAL)
        assert start.estimated_execution_time_sec == pytest.approx(expected_estimate)

        finish = find_record(caplog, "Executed quantum circuit")
        message = finish.getMessage()
        assert "elapsed_time_sec=" in message
        assert f"estimated_execution_time_sec={expected_estimate:.6f}" in message
        assert "overhead_time_sec=" in message
        assert "shots=10" in message
        assert "pulse_duration_ns=1000.000" in message
        assert f"shot_interval_ns={SHOT_INTERVAL:.3f}" in message
        assert isinstance(finish.elapsed_time_sec, float)
        assert finish.elapsed_time_sec >= 0
        assert finish.estimated_execution_time_sec == pytest.approx(expected_estimate)
        assert finish.overhead_time_sec == pytest.approx(
            finish.elapsed_time_sec - expected_estimate
        )
        assert finish.shots == shots
        assert finish.pulse_duration_ns == 1000.0
        assert finish.shot_interval_ns == float(SHOT_INTERVAL)
        # readout_duration_ns is folded into pulse_duration_ns, not logged.
        for record in (start, finish):
            assert "readout_duration_ns" not in record.getMessage()
            assert not hasattr(record, "readout_duration_ns")

    def test_pulse_duration_includes_readout(self, backend, experiment, caplog):
        set_readout(experiment)
        experiment.measure.return_value.get_counts.return_value = {"0": 10}
        schedule = MagicMock()
        schedule.duration = 1000.0
        shots = 10
        expected_pulse = 1000.0 + READOUT_TOTAL
        expected_estimate = (expected_pulse + SHOT_INTERVAL) * shots * 1e-9

        with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
            backend._execute(schedule, shots=shots)

        start = find_record(caplog, "Executing quantum circuit")
        message = start.getMessage()
        assert f"pulse_duration_ns={expected_pulse:.3f}" in message
        assert f"estimated_execution_time_sec={expected_estimate:.6f}" in message
        assert start.pulse_duration_ns == expected_pulse
        assert start.estimated_execution_time_sec == pytest.approx(expected_estimate)

        finish = find_record(caplog, "Executed quantum circuit")
        message = finish.getMessage()
        assert f"pulse_duration_ns={expected_pulse:.3f}" in message
        assert f"estimated_execution_time_sec={expected_estimate:.6f}" in message
        assert finish.pulse_duration_ns == expected_pulse
        assert finish.estimated_execution_time_sec == pytest.approx(expected_estimate)
        assert finish.overhead_time_sec == pytest.approx(
            finish.elapsed_time_sec - expected_estimate
        )

        for record in (start, finish):
            assert "readout_duration_ns" not in record.getMessage()
            assert not hasattr(record, "readout_duration_ns")

    def test_readout_without_numeric_pulse_duration(self, backend, experiment, caplog):
        set_readout(experiment)
        experiment.measure.return_value.get_counts.return_value = {"0": 1}

        with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
            backend._execute(MagicMock(), shots=1)

        start = find_record(caplog, "Executing quantum circuit")
        assert "pulse_duration_ns=None" in start.getMessage()
        assert start.pulse_duration_ns is None
        assert start.estimated_execution_time_sec is None
        finish = find_record(caplog, "Executed quantum circuit")
        assert finish.pulse_duration_ns is None
        assert finish.overhead_time_sec is None
        for record in (start, finish):
            assert "readout_duration_ns" not in record.getMessage()
            assert not hasattr(record, "readout_duration_ns")

    def test_handles_schedule_without_numeric_duration(
        self, backend, experiment, caplog
    ):
        experiment.measure.return_value.get_counts.return_value = {"1": 5}
        schedule = MagicMock()  # duration is a MagicMock, not numeric

        with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
            counts = backend._execute(schedule, shots=5)

        assert counts == {"1": 5}
        start = find_record(caplog, "Executing quantum circuit")
        assert "pulse_duration_ns=None" in start.getMessage()
        assert "estimated_execution_time_sec=None" in start.getMessage()
        assert start.pulse_duration_ns is None
        assert start.estimated_execution_time_sec is None
        finish = find_record(caplog, "Executed quantum circuit")
        assert "overhead_time_sec=None" in finish.getMessage()
        assert finish.overhead_time_sec is None
        assert finish.estimated_execution_time_sec is None
        assert isinstance(finish.elapsed_time_sec, float)


PROGRAM = """OPENQASM 3.0;
include "stdgates.inc";
qubit[1] q;
bit[1] c;
x q[0];
c[0] = measure q[0];
"""


class TestExecuteObservability:
    @pytest.fixture
    def exporter(self, qubex_backend_module, mocker):
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        mocker.patch.object(
            qubex_backend_module,
            "tracer",
            provider.get_tracer(qubex_backend_module.__name__),
        )
        return exporter

    def test_logs_phase_timings_and_sets_span_attributes(
        self,
        QubexBackend,
        backend,
        experiment,
        exporter,
        caplog,
        mocker,
    ):
        mocker.patch.object(QubexBackend, "is_active", return_value=True)
        mocker.patch.object(QubexBackend, "_readout_calibration")
        schedule = MagicMock()
        schedule.duration = 1000.0
        mocker.patch.object(backend._compiler, "compile", return_value=schedule)
        experiment.measure.return_value.get_counts.return_value = {"1": 7, "0": 0}
        shots = 100

        with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
            counts, _ = backend.execute(PROGRAM, shots=shots)

        assert counts == {"1": 7}
        experiment.connect.assert_called_once_with()

        connect = find_record(caplog, "Qubex experiment connect successfully")
        assert "elapsed_time_sec=" in connect.getMessage()
        assert isinstance(connect.elapsed_time_sec, float)

        calibration = find_record(caplog, "Readout calibration completed")
        assert "elapsed_time_sec=" in calibration.getMessage()
        assert isinstance(calibration.elapsed_time_sec, float)

        compile_record = find_record(caplog, "Compiled quantum circuit")
        message = compile_record.getMessage()
        assert "elapsed_time_sec=" in message
        assert "num_qubits=1" in message
        assert "num_clbits=1" in message
        assert "depth=" in message
        assert "pulse_duration_ns=1000.000" in message
        assert isinstance(compile_record.elapsed_time_sec, float)
        assert compile_record.num_qubits == 1
        assert compile_record.num_clbits == 1
        assert compile_record.depth >= 1
        assert compile_record.pulse_duration_ns == 1000.0

        spans = {span.name: span for span in exporter.get_finished_spans()}
        assert "device_gateway.connect" in spans
        assert "device_gateway._readout_calibration" in spans
        compile_attrs = spans["device_gateway.compile"].attributes
        assert compile_attrs["device_gateway.pulse_duration_ns"] == 1000.0
        execute_attrs = spans["device_gateway._execute"].attributes
        assert execute_attrs["device_gateway.shots"] == shots
        assert execute_attrs["device_gateway.shot_interval_ns"] == float(SHOT_INTERVAL)
        assert execute_attrs["device_gateway.pulse_duration_ns"] == 1000.0
        assert execute_attrs[
            "device_gateway.estimated_execution_time_sec"
        ] == pytest.approx((1000.0 + SHOT_INTERVAL) * shots * 1e-9)
        assert "device_gateway.readout_duration_ns" not in execute_attrs

    def test_span_pulse_duration_includes_readout(
        self,
        QubexBackend,
        backend,
        experiment,
        exporter,
        caplog,
        mocker,
    ):
        mocker.patch.object(QubexBackend, "is_active", return_value=False)
        set_readout(experiment)
        schedule = MagicMock()
        schedule.duration = 1000.0
        mocker.patch.object(backend._compiler, "compile", return_value=schedule)
        experiment.measure.return_value.get_counts.return_value = {"0": 3}
        shots = 100
        expected_pulse = 1000.0 + READOUT_TOTAL

        with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
            backend.execute(PROGRAM, shots=shots)

        compile_record = find_record(caplog, "Compiled quantum circuit")
        assert f"pulse_duration_ns={expected_pulse:.3f}" in compile_record.getMessage()
        assert compile_record.pulse_duration_ns == expected_pulse

        spans = {span.name: span for span in exporter.get_finished_spans()}
        compile_attrs = spans["device_gateway.compile"].attributes
        assert compile_attrs["device_gateway.pulse_duration_ns"] == expected_pulse
        execute_attrs = spans["device_gateway._execute"].attributes
        assert execute_attrs["device_gateway.pulse_duration_ns"] == expected_pulse
        # Readout must be counted exactly once in the estimate.
        assert execute_attrs[
            "device_gateway.estimated_execution_time_sec"
        ] == pytest.approx((expected_pulse + SHOT_INTERVAL) * shots * 1e-9)
        assert "device_gateway.readout_duration_ns" not in execute_attrs

    def test_readout_without_numeric_pulse_duration_omits_attributes(
        self,
        QubexBackend,
        backend,
        experiment,
        exporter,
        mocker,
    ):
        mocker.patch.object(QubexBackend, "is_active", return_value=False)
        set_readout(experiment)
        mocker.patch.object(backend._compiler, "compile", return_value=MagicMock())
        experiment.measure.return_value.get_counts.return_value = {"0": 1}

        backend.execute(PROGRAM, shots=1)

        spans = {span.name: span for span in exporter.get_finished_spans()}
        execute_attrs = spans["device_gateway._execute"].attributes
        assert "device_gateway.readout_duration_ns" not in execute_attrs
        assert "device_gateway.pulse_duration_ns" not in execute_attrs
        assert "device_gateway.estimated_execution_time_sec" not in execute_attrs

    def test_omits_pulse_attributes_without_numeric_duration(
        self,
        QubexBackend,
        backend,
        experiment,
        exporter,
        mocker,
    ):
        mocker.patch.object(QubexBackend, "is_active", return_value=False)
        mocker.patch.object(backend._compiler, "compile", return_value=MagicMock())
        experiment.measure.return_value.get_counts.return_value = {"0": 1}

        backend.execute(PROGRAM, shots=1)

        spans = {span.name: span for span in exporter.get_finished_spans()}
        assert "device_gateway.connect" not in spans
        assert (
            "device_gateway.pulse_duration_ns"
            not in spans["device_gateway.compile"].attributes
        )
        execute_attrs = spans["device_gateway._execute"].attributes
        assert execute_attrs["device_gateway.shot_interval_ns"] == float(SHOT_INTERVAL)
        assert "device_gateway.pulse_duration_ns" not in execute_attrs
        assert "device_gateway.estimated_execution_time_sec" not in execute_attrs
        assert "device_gateway.readout_duration_ns" not in execute_attrs
