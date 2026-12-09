"""ssp4sim backend: the SSP/FMI engine from the ssp4sim project.

ssp4sim is a C++ engine with Python bindings (``pyssp4sim``) published as
Linux x86_64 wheels on the project's GitHub releases -- it is not on
PyPI, so the wheel is pinned as a direct reference in this package's base
dependencies, guarded by a platform marker because only Linux x86_64 is
published:

    pyssp4sim @ https://github.com/pyssporg/ssp4sim/releases/download/v0.4.1/pyssp4sim-0.4.1-cp39-abi3-linux_x86_64.whl

The engine is driven by a JSON configuration file and is executed in a
child process for two reasons: it does not reliably return control to
the interpreter after a simulation, and the wheels statically link
libstdc++ while leaving its symbols interposable -- loading
``pyssp4sim`` after a dynamic ``libstdc++.so.6`` is already in the
process (for example via numpy -> OpenBLAS -> libgfortran) cross-wires
the two copies and segfaults during configuration parsing. The child is
therefore run as a bare script that imports ``pyssp4sim`` before
anything else can load a dynamic libstdc++. Additionally, the v0.3.1
wheels contain AVX-512 instructions and crash with SIGILL on CPUs
without AVX-512 support.

The engine loads unpacked FMU directories natively, so the runtime SSP is
prepared with ``repackage_fmus=False``. After the child exits, the graph
and tree diagnostic files it leaves in the workspace are removed.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from pyssp_simulate.interface import (
    Simulator,
    engine_override_path,
    import_module_available,
)
from pyssp_simulate.result import SimulationResult, read_result_csv
from pyssp_simulate.runtime import prepare_runtime_ssp
from pyssp_simulate.spec import SimulationSpec

_CHILD_SCRIPT = Path(__file__).resolve().parent / "ssp4sim_child.py"

#: Environment variable pointing at a directory containing a ``pyssp4sim``
#: package, overriding the pip-installed wheel.
SSP4SIM_PATH_ENV = "SSP4SIM_PYTHON_PATH"

_INVALID_OVERRIDE_REASON = (
    f"{SSP4SIM_PATH_ENV} is set but does not contain a "
    "`pyssp4sim` package; unset it to use the pip-installed engine"
)

#: Diagnostics the engine drops into its working directory. They are not part
#: of the run contract, so the backend removes them after the child exits.
DIAGNOSTIC_ARTIFACTS = ("graph_output.dot", "model_graph.dot", "tree_output.txt")


class SSP4SimSimulator(Simulator):
    name = "ssp4sim"
    install_hint = (
        "Install the pyssp4sim wheel from the ssp4sim GitHub releases "
        "(Linux x86_64 only), or point "
        f"{SSP4SIM_PATH_ENV} at a directory containing a pyssp4sim "
        "package (for example a source build); see "
        "https://github.com/pyssporg/ssp4sim/releases."
    )

    #: Seconds to wait for the engine child before giving up. A hung engine
    #: must fail the run instead of blocking the caller forever.
    DEFAULT_TIMEOUT_S = 600.0

    def __init__(self, timeout: float = DEFAULT_TIMEOUT_S) -> None:
        self.timeout = timeout

    @classmethod
    def available(cls) -> tuple[bool, str | None]:
        if engine_override_path(SSP4SIM_PATH_ENV, "pyssp4sim") is not None:
            return True, None
        if os.environ.get(SSP4SIM_PATH_ENV):
            return False, _INVALID_OVERRIDE_REASON
        if import_module_available("pyssp4sim"):
            return True, None
        return False, "the `pyssp4sim` package is not installed"

    def simulate(self, spec: SimulationSpec) -> SimulationResult:
        """Run one simulation in the ssp4sim child process.

        :raises RuntimeError: when ``SSP4SIM_PYTHON_PATH`` is set but does
            not contain a ``pyssp4sim`` package.
        :raises ValueError: when the spec carries no explicit tolerance.
        :raises TimeoutError: when the child does not finish within
            ``timeout`` seconds (default :attr:`DEFAULT_TIMEOUT_S`).
        :raises RuntimeError: when the child exits non-zero or writes no
            result file.
        """
        if os.environ.get(SSP4SIM_PATH_ENV) and (
            engine_override_path(SSP4SIM_PATH_ENV, "pyssp4sim") is None
        ):
            raise RuntimeError(_INVALID_OVERRIDE_REASON)
        # The engine rejects a configuration without the key ("Config:
        # missing key: simulation.tolerance"), so requiring it explicitly is
        # the only alternative to substituting a value of our own.
        if spec.tolerance is None:
            raise ValueError(
                "ssp4sim requires an explicit tolerance; pass tolerance=..."
            )
        step = spec.effective_step_size()

        with spec.workspace() as work:
            # ssp4sim loads unpacked FMU directories natively, so the runtime
            # package keeps that layout in its root and archive.
            with prepare_runtime_ssp(spec.ssp, repackage_fmus=False) as runtime:
                result_path = work / "result.csv"
                config_path = work / "config.json"
                log_path = work / "ssp4sim.log"
                config = _config_payload(
                    spec=spec,
                    runtime_root=runtime.root,
                    ssd_name=runtime.ssd_name,
                    work_dir=work,
                    result_file=result_path,
                    log_file=log_path,
                    step=step,
                )
                config_path.write_text(json.dumps(config, indent=2))

                runtime_s = _execute_config(config_path, self.timeout)

                for name in DIAGNOSTIC_ARTIFACTS:
                    (work / name).unlink(missing_ok=True)

                if not result_path.is_file():
                    raise RuntimeError(
                        f"ssp4sim did not produce a result file at {result_path}"
                    )
                data = read_result_csv(
                    result_path, root_system=runtime.container_names, non_numeric="drop"
                )

        result = SimulationResult(
            data=data,
            backend=self.name,
            spec=spec,
            runtime_s=runtime_s,
            artifacts=(config_path, log_path) if log_path.is_file() else (config_path,),
        )
        if spec.result_file is not None:
            result.write_csv(spec.result_file)
        return result


def _execute_config(config_path: Path, timeout: float) -> float:
    """Run the engine child against ``config_path`` and return runtime seconds.

    The child inherits the current working directory, so relative paths in
    the configuration resolve exactly as they do when the engine is invoked
    directly.

    :raises TimeoutError: when the child does not finish within ``timeout``.
    :raises RuntimeError: when the child exits non-zero.
    """
    start = time.perf_counter()
    # Run as a bare script (not ``python -m``): the child must import
    # pyssp4sim before anything loads a dynamic libstdc++ (see the module
    # docstring).
    try:
        process = subprocess.run(
            [sys.executable, str(_CHILD_SCRIPT), str(config_path)],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_child_environment(),
        )
    except subprocess.TimeoutExpired as error:
        raise TimeoutError(f"ssp4sim did not finish within {timeout} s") from error
    runtime_s = time.perf_counter() - start

    if process.returncode != 0:
        raise RuntimeError(
            f"ssp4sim failed with exit code {process.returncode}:\n"
            f"{process.stderr.strip()}"
        )
    return runtime_s


def _child_environment() -> dict[str, str] | None:
    """Environment for the engine child; ``None`` inherits the current one.

    When ``SSP4SIM_PYTHON_PATH`` is set, its directory is prepended to the
    child's ``PYTHONPATH`` so the child imports the override ``pyssp4sim``
    package instead of the pip-installed wheel.
    """
    override = engine_override_path(SSP4SIM_PATH_ENV, "pyssp4sim")
    if override is None:
        return None
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        override if not existing else override + os.pathsep + existing
    )
    return env


def _config_payload(
    *,
    spec: SimulationSpec,
    runtime_root: Path,
    ssd_name: str,
    work_dir: Path,
    result_file: Path,
    log_file: Path,
    step: float,
) -> dict:
    """Build the ssp4sim simulation configuration (its own JSON schema)."""
    recording_interval = (
        spec.recording_interval if spec.recording_interval is not None else step
    )
    executor = {
        "method": spec.executor_method,
        "thread_pool_workers": 5,
        "forward_derivatives": True,
        "sub_step": step,
        "jacobi": {"parallel": True, "method": 1},
        "seidel": {"parallel": False},
    }
    if spec.executor_options:
        executor.update(spec.executor_options)

    simulation = {
        "ssp": str(runtime_root),
        "ssd": ssd_name,
        "start_time": spec.start_time,
        "stop_time": spec.stop_time,
        "timestep": step,
        "tolerance": spec.tolerance,
        # ssp4sim 0.4 removed simulation.realtime; 0 = unlimited, 1.0 = realtime.
        "speed": 1.0 if spec.realtime else 0.0,
        "working_dir": str(work_dir),
        "executor": executor,
        "recording": {
            "enable": True,
            "wait_for": True,
            "interval": recording_interval,
            "result_file": str(result_file),
            "csv": {
                "enable": True,
                "file": str(result_file),
                "interval": recording_interval,
            },
            "influx": {"enable": False},
        },
        "log": {
            "file": str(log_file),
            "level_terminal": "error",
            "level_file": "info",
            "level_json": "disable",
            "level_cutelog": "disable",
            "fmu": spec.log_fmu,
        },
    }
    return {"simulation": simulation}


SIMULATOR = SSP4SimSimulator
