import logging
import math
import time

import numpy as np
from opentelemetry import trace
from qiskit.qasm3 import loads
from qiskit.result import Counts, LocalReadoutMitigator, ProbDistribution
from qubex.backend.quel3 import Quel3BackendController
from qubex.experiment import Experiment
from qubex.measurement.measurement_defaults import DEFAULT_SHOTS
from qubex.pulse import PulseSchedule
from qubex.version import get_version

from device_gateway.core.base_backend import SUCCESS_MESSAGE, BaseBackend
from device_gateway.plugins.qubex.compiler import QubexCompiler

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


def _fmt(value: float | None, spec: str) -> str:
    """Format an optional float for human-readable log messages."""
    return "None" if value is None else format(value, spec)


def _as_finite_float(value: object) -> float | None:
    """Return value as float if it is a finite real number (not bool), else None."""
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    ):
        return float(value)
    return None


class QubexBackend(BaseBackend):
    def __init__(self, device_type: str, config: dict, plugin_config: dict):
        super().__init__(device_type, config, plugin_config)
        logger.info(f"Qubex version: {get_version()}")
        chip_id = plugin_config["chip_id"]
        context = {"chip_id": chip_id}
        config_dir = plugin_config["config_dir"].format_map(context)
        params_dir = plugin_config["params_dir"].format_map(context)
        calib_note_path = plugin_config["calib_note_path"].format_map(context)
        configuration_mode = plugin_config["configuration_mode"]
        shot_interval = plugin_config["shot_interval"]
        self._shot_interval = shot_interval
        self._execute_readout_calibration = True
        self.classical_registers: list[str] = []
        self._experiment = Experiment(
            chip_id=chip_id,
            qubits=self.physical_ids,
            config_dir=config_dir,
            params_dir=params_dir,
            calib_note_path=calib_note_path,
            configuration_mode=configuration_mode,
        )
        controller = self._experiment.backend_controller
        if (
            isinstance(controller, Quel3BackendController)
            and "quelware_client_token" in plugin_config
        ):
            token = plugin_config["quelware_client_token"]
            controller.set_quelware_pat_provider(lambda: token)
        self._compiler = QubexCompiler(self)
        # NOTE: never log quelware_client_token here.
        num_qubits = len(self.physical_ids)
        readout_duration_ns = self._get_readout_duration_ns()
        logger.info(
            f"Qubex backend configured: chip_id={chip_id} "
            f"configuration_mode={configuration_mode} "
            f"shot_interval_ns={shot_interval} num_qubits={num_qubits} "
            f"readout_duration_ns={_fmt(readout_duration_ns, '.3f')}",
            extra={
                "chip_id": chip_id,
                "configuration_mode": configuration_mode,
                "shot_interval_ns": shot_interval,
                "num_qubits": num_qubits,
                "readout_duration_ns": readout_duration_ns,
            },
        )

    def _get_pulse_duration_ns(self, circuit: PulseSchedule) -> float | None:
        """Return the pulse schedule duration in ns, or None if unavailable."""
        return _as_finite_float(getattr(circuit, "duration", None))

    def _get_readout_duration_ns(self) -> float | None:
        """Return the total readout duration in ns, or None if unavailable.

        The compiled PulseSchedule contains gates only; Experiment.measure()
        appends the readout pulse, which occupies
        ``pre_margin + duration + post_margin`` (resolved by Experiment from
        measurement_defaults.yaml).
        """
        values = [
            _as_finite_float(getattr(self._experiment, name, None))
            for name in (
                "readout_pre_margin",
                "readout_duration",
                "readout_post_margin",
            )
        ]
        total = 0.0
        for value in values:
            if value is None or value < 0:
                return None
            total += value
        return total

    def _estimate_execution_time_sec(
        self,
        pulse_duration_ns: float,
        shots: int,
        readout_duration_ns: float | None = None,
    ) -> float:
        """Estimate the on-device execution time in seconds.

        Each shot takes the pulse duration, the readout duration (if known),
        and the configured shot interval.
        """
        return (
            (
                pulse_duration_ns
                + (readout_duration_ns or 0.0)
                + float(self._shot_interval)
            )
            * shots
            * 1e-9
        )

    @property
    def physical_map(self):
        """
        Returns the physical index to physical label mapping.
        The mapping is in the format physical_map: {'qubits': {0: 'Q29', 1: 'Q30', 2: 'Q31'}, 'couplings': {(2, 0): ('Q31', 'Q29'), (2, 1): ('Q31', 'Q30')}}"}
        """
        device_topology = self.device_topology
        qubits = {
            qubit[
                "id"
            ]: f"{self._experiment.get_qubit_label(int(qubit['physical_id']))}"
            for qubit in device_topology["qubits"]
        }
        couplings = {
            (c["control"], c["target"]): (
                qubits[c["control"]],
                qubits[c["target"]],
            )
            for c in device_topology["couplings"]
        }
        return {"qubits": qubits, "couplings": couplings}

    def _search_qubit_by_id(self, id):
        for qubit in self.device_topology.get("qubits", []):
            if qubit.get("id") == id:
                return qubit
        return None

    def _build_classifier(self):
        """
        Build the classifier for a given qubit.
        This method is called during the initialization of the QubexBackend.
        """
        note = {}
        for qubit in self.qubits:
            logger.info(f"Building classifier for qubit {qubit}")
            res = self._experiment.build_classifier(
                targets=qubit, plot=False, shot_interval=self._shot_interval
            )
            note[qubit] = {
                "p0m1": 1 - res["readout_fidelities"][qubit][0],
                "p1m0": 1 - res["readout_fidelities"][qubit][1],
            }
        return note

    def _readout_calibration(self):
        """
        Perform readout calibration for the qubits.
        This method is called during the initialization of the QubexBackend.
        """
        readout_errors = self._build_classifier()
        self._update_device_topology_readout_errors(readout_errors)

    def _update_device_topology_readout_errors(self, readout_errors):
        """
        Update the device topology with readout errors.
        This method is called during the initialization of the QubexBackend.
        """
        device_topology = self.device_topology
        for qubit in self.qubits:
            id = self.physical_index(qubit)
            qubit_info = self._search_qubit_by_id(id)
            if qubit_info is not None:
                qubit_info["meas_error"]["prob_meas1_prep0"] = readout_errors[qubit][
                    "p0m1"
                ]
                qubit_info["meas_error"]["prob_meas0_prep1"] = readout_errors[qubit][
                    "p1m0"
                ]
            logger.info(
                f"Updated readout errors for qubit {qubit}: {qubit_info['meas_error']}"
            )
            device_topology["qubits"][id] = qubit_info
        self.save_device_topology(device_topology)

    def _execute(self, circuit: PulseSchedule, shots: int = DEFAULT_SHOTS):
        """
        Execute the compiled circuit for a specified number of shots.
        The compiled_circuit is produced by the PulseSchedule class.
        """
        shot_interval_ns = float(self._shot_interval)
        pulse_duration_ns = self._get_pulse_duration_ns(circuit)
        readout_duration_ns = self._get_readout_duration_ns()
        estimated_execution_time_sec = (
            self._estimate_execution_time_sec(
                pulse_duration_ns, shots, readout_duration_ns=readout_duration_ns
            )
            if pulse_duration_ns is not None
            else None
        )
        logger.info(
            f"Executing quantum circuit: shots={shots} "
            f"pulse_duration_ns={_fmt(pulse_duration_ns, '.3f')} "
            f"readout_duration_ns={_fmt(readout_duration_ns, '.3f')} "
            f"shot_interval_ns={shot_interval_ns:.3f} "
            f"estimated_execution_time_sec={_fmt(estimated_execution_time_sec, '.6f')}",
            extra={
                "shots": shots,
                "pulse_duration_ns": pulse_duration_ns,
                "readout_duration_ns": readout_duration_ns,
                "shot_interval_ns": shot_interval_ns,
                "estimated_execution_time_sec": estimated_execution_time_sec,
            },
        )
        start_time = time.perf_counter()
        counts = self._experiment.measure(
            circuit,
            mode="single",
            n_shots=shots,
            shot_interval=self._shot_interval,
            reset_awg_and_capunits=True,
        ).get_counts(targets=self.classical_registers)
        elapsed_time_sec = time.perf_counter() - start_time
        overhead_time_sec = (
            elapsed_time_sec - estimated_execution_time_sec
            if estimated_execution_time_sec is not None
            else None
        )
        logger.info(
            f"Executed quantum circuit: elapsed_time_sec={elapsed_time_sec:.6f} "
            f"estimated_execution_time_sec={_fmt(estimated_execution_time_sec, '.6f')} "
            f"overhead_time_sec={_fmt(overhead_time_sec, '.6f')} "
            f"shots={shots} "
            f"pulse_duration_ns={_fmt(pulse_duration_ns, '.3f')} "
            f"readout_duration_ns={_fmt(readout_duration_ns, '.3f')} "
            f"shot_interval_ns={shot_interval_ns:.3f}",
            extra={
                "elapsed_time_sec": elapsed_time_sec,
                "estimated_execution_time_sec": estimated_execution_time_sec,
                "overhead_time_sec": overhead_time_sec,
                "shots": shots,
                "pulse_duration_ns": pulse_duration_ns,
                "readout_duration_ns": readout_duration_ns,
                "shot_interval_ns": shot_interval_ns,
            },
        )
        return counts

    def execute(self, program: str, shots: int = 1024) -> tuple[dict, str]:
        """Execute the compiled circuit for a specified number of shots.
        The compiled_circuit is produced by the PulseSchedule class.
        """
        if self.is_active() and self._execute_readout_calibration:
            start_time = time.perf_counter()
            with tracer.start_as_current_span("device_gateway.connect"):
                self._experiment.connect()
            elapsed_time_sec = time.perf_counter() - start_time
            logger.info(
                "Qubex experiment connect successfully: "
                f"elapsed_time_sec={elapsed_time_sec:.3f}",
                extra={"elapsed_time_sec": elapsed_time_sec},
            )
            logger.info("Performing readout calibration")
            start_time = time.perf_counter()
            with tracer.start_as_current_span("device_gateway._readout_calibration"):
                self._readout_calibration()
            elapsed_time_sec = time.perf_counter() - start_time
            logger.info(
                f"Readout calibration completed: elapsed_time_sec={elapsed_time_sec:.3f}",
                extra={"elapsed_time_sec": elapsed_time_sec},
            )
            self._execute_readout_calibration = False
        qc = loads(program)
        num_qubits = qc.num_qubits
        num_clbits = qc.num_clbits
        depth = qc.depth()
        with tracer.start_as_current_span("device_gateway.compile") as span:
            if span.is_recording():
                span.set_attribute("device_gateway.circuit.num_qubits", num_qubits)
                span.set_attribute("device_gateway.circuit.num_clbits", num_clbits)
                span.set_attribute("device_gateway.circuit.depth", depth)
            start_time = time.perf_counter()
            compiled_circuit = self._compiler.compile(qc)
            elapsed_time_sec = time.perf_counter() - start_time
            pulse_duration_ns = self._get_pulse_duration_ns(compiled_circuit)
            if span.is_recording() and pulse_duration_ns is not None:
                span.set_attribute(
                    "device_gateway.pulse_duration_ns", pulse_duration_ns
                )
        logger.info(
            f"Compiled quantum circuit: elapsed_time_sec={elapsed_time_sec:.3f} "
            f"num_qubits={num_qubits} num_clbits={num_clbits} depth={depth} "
            f"pulse_duration_ns={_fmt(pulse_duration_ns, '.3f')}",
            extra={
                "elapsed_time_sec": elapsed_time_sec,
                "num_qubits": num_qubits,
                "num_clbits": num_clbits,
                "depth": depth,
                "pulse_duration_ns": pulse_duration_ns,
            },
        )
        readout_duration_ns = self._get_readout_duration_ns()
        with tracer.start_as_current_span("device_gateway._execute") as span:
            if span.is_recording():
                span.set_attribute("device_gateway.shots", shots)
                span.set_attribute(
                    "device_gateway.shot_interval_ns", float(self._shot_interval)
                )
                if readout_duration_ns is not None:
                    span.set_attribute(
                        "device_gateway.readout_duration_ns", readout_duration_ns
                    )
                if pulse_duration_ns is not None:
                    span.set_attribute(
                        "device_gateway.pulse_duration_ns", pulse_duration_ns
                    )
                    span.set_attribute(
                        "device_gateway.estimated_execution_time_sec",
                        self._estimate_execution_time_sec(
                            pulse_duration_ns,
                            shots,
                            readout_duration_ns=readout_duration_ns,
                        ),
                    )
            counts = self._execute(compiled_circuit, shots=shots)
        counts = {k: v for k, v in counts.items() if v != 0}
        logger.info(f"counts={counts}")
        return counts, SUCCESS_MESSAGE

    def qubex_error_mitigation(
        self,
        counts,
        shots,
        measured_qubits,
    ) -> dict[str, int]:
        """
        Mitigate the measurement result.
        """
        physical_qubits = []
        for qubit in measured_qubits:
            physical_qubits.append(self.physical_label(qubit))
        total = sum(counts.values())
        probabilities = {key: count / total for key, count in counts.items()}
        labels = [f"{i}" for i in probabilities.keys()]
        prob = np.array(list(probabilities.values()))
        cm_inv = self._experiment.get_inverse_confusion_matrix(
            targets=self.classical_registers
        )
        mitigated_prob = prob @ cm_inv
        prob_dict = dict(zip(labels, mitigated_prob))
        mitigated_counts = {k: int(v * shots) for k, v in prob_dict.items()}
        return mitigated_counts

    def qiskit_error_mitigation(
        self,
        counts,
        shots,
        measured_qubits,
    ) -> dict[str, int]:
        assignment_matrices = []
        qubits = self.device_topology["qubits"]
        n_qubits = len(measured_qubits)

        # LocalReadoutMitigator (used below) creates a vector of length 2^(#qubits).
        if n_qubits > 32:  # If #qubits is 32, it requires a memory of 32GB.
            # TODO rename pseudo_inverse to local_amat_inverse after the Web API schema is changed
            raise ValueError(
                "input measured_qubits is too large, it requires a memory of over 32GB"
            )

        for id in measured_qubits:
            mes_error = qubits[id]["meas_error"]
            amat = np.array(
                [
                    [1 - mes_error["prob_meas1_prep0"], mes_error["prob_meas0_prep1"]],
                    [mes_error["prob_meas1_prep0"], 1 - mes_error["prob_meas0_prep1"]],
                ],
                dtype=float,
            )
            assignment_matrices.append(amat)
        local_mitigator = LocalReadoutMitigator(assignment_matrices)
        bin_counts = {f"0b{k}": v for k, v in counts.items()}

        # TODO The Web API data type for count is unsigned int.
        # So after getting the nearest_prob, the count count is cast to an int. This reduces the accuracy.
        # As the data returned to the user, it should be selectable not only counts (int) but also quasi-distribution (float).
        # TODO estimation jobs should be calculated by LocalReadoutMitigator.expectation_value
        # It needs to specify memory_slots of Counts and num_bits of binary_probabilities(...) to prevent
        # the leading zeros in each bit string from being removed.
        quasi_dist = local_mitigator.quasi_probabilities(
            Counts(bin_counts, memory_slots=n_qubits)
        )
        logger.info(f"quasi_dist : {quasi_dist}")
        nearest_prob: ProbDistribution = quasi_dist.nearest_probability_distribution()  # type: ignore
        logger.info(f"nearest_prob : {nearest_prob}")
        bin_prob = nearest_prob.binary_probabilities(num_bits=n_qubits)
        logger.info(f"bin prob :{bin_prob}")
        mitigated_counts = {k: int(v * shots) for k, v in bin_prob.items()}
        return mitigated_counts
