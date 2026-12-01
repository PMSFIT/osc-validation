"""Tool wrapper for AVL Scenario Designer."""

import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from osi_utilities import ChannelSpecification, MessageType

from osc_validation.tools.metadata import OSC_ENGINE_ERRORS_METADATA_KEY
from osc_validation.tools.osctool import OSCTool
from osc_validation.tools.scenario_designer_runner import LICENSE_EXIT_CODE
from osc_validation.utils.osi_channel_specification import OSIChannelSpecValidator
from osc_validation.utils.sdcsv2osi import csv2osi

RUNNER_SCRIPT = Path(__file__).with_name("scenario_designer_runner.py")

# Scenario Designer logs as "<date> <time> <LEVEL> <message>".
ERROR_LOG_LINE = re.compile(r"^\S+ \S+ ((?:ERROR|CRITICAL) .*)$")


class ScenarioDesigner(OSCTool):
    """Tool wrapper for AVL Scenario Designer.

    The tool path is Scenario Designer's Python interpreter ``sdt_python``
    (in the ``bin`` directory of the installation). It runs
    ``scenario_designer_runner.py``, which simulates the scenario through the
    Scenario Designer Python API and exports the entity traces to a CSV file.
    The traces are then converted into the requested OSI trace.

    Running a simulation requires a Scenario Designer license. Floating
    license checkouts can fail temporarily, so if no license is available,
    the simulation is retried once after ``license_retry_delay`` seconds.
    """

    license_retry_delay = 30.0

    def __init__(self, tool_path=None):
        super().__init__(self.resolve_tool_path(tool_path, "sdt_python"))

    def get_version(self) -> list[str]:
        """Read the release from the installation; no license is needed."""
        for directory in self.tool_path.resolve().parents:
            release_cfg = directory / "etc" / "astlauncher" / "release.cfg"
            if release_cfg.is_file():
                lines = release_cfg.read_text(errors="replace").splitlines()
                release = lines[0].strip("* \t").upper() if lines else "unknown release"
                return [
                    f"AVL Scenario Designer {release}",
                    f"Installation: {directory}",
                ]
        return ["unknown version"]

    def run(
        self,
        osc_path: Path,
        odr_path: Path,
        osi_output_spec: ChannelSpecification,
        log_path: Path = None,
        rate: float = 0.05,
    ) -> ChannelSpecification:
        """Simulate the scenario with Scenario Designer and return the OSI trace.

        Args:
            osc_path (Path): Path to the OpenSCENARIO (.xosc) file.
            odr_path (Path): Path to the OpenDRIVE (.xodr) file. Replaces the
                road network referenced by the scenario, if given.
            osi_output_spec (ChannelSpecification): Requested OSI channel
                specification of the output trace. Allowed message types are
                ``GroundTruth`` and ``SensorView``; if none is given, a
                SensorView trace is written.
            log_path (Path, optional): Directory where the Scenario Designer
                console log will be stored. If ``None``, the output is only
                forwarded to stdout/stderr.
            rate (float, optional): Time step of the output trace in seconds.
                Scenario Designer simulates with its own fixed time step
                (0.1 s in 2026 R2); its traces are linearly interpolated at
                multiples of ``rate``. Defaults to 0.05.

        Returns:
            ChannelSpecification: Specification of the output OSI channel.

        Raises:
            InvalidSpecificationError: If the requested OSI output specification
                is invalid or unsupported.
            RuntimeError: If the trace could not be generated.
        """
        requested_spec_validator = OSIChannelSpecValidator(
            allowed_message_types=[MessageType.GROUND_TRUTH, MessageType.SENSOR_VIEW]
        )
        requested_spec_validator(osi_output_spec)

        # The entity traces are kept next to the output trace for inspection.
        output_path = Path(osi_output_spec.path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        traces_csv = output_path.with_name(f"{output_path.stem}_scenario_designer.csv")
        traces_csv.unlink(missing_ok=True)

        cmd = [
            str(self.tool_path),
            str(RUNNER_SCRIPT),
            "--xosc",
            str(osc_path),
            "--output",
            str(traces_csv),
        ]
        if odr_path is not None:
            cmd.extend(["--xodr", str(odr_path)])

        cmd_str = " ".join(cmd)
        logging.info("Running Scenario Designer with command: '%s'", cmd_str)

        console = ""
        for attempt in range(2):
            if attempt:
                logging.warning(
                    "No Scenario Designer license available, retrying in %s s",
                    self.license_retry_delay,
                )
                time.sleep(self.license_retry_delay)
            result = subprocess.run(
                cmd,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                check=False,
            )
            if result.stdout:
                print(result.stdout, end="")
            if result.stderr:
                print(result.stderr, end="", file=sys.stderr)
            console += (
                f"$ {cmd_str}\n"
                f"exit code: {result.returncode}\n\n"
                f"--- stdout ---\n{result.stdout or ''}\n"
                f"--- stderr ---\n{result.stderr or ''}\n"
            )
            if result.returncode != LICENSE_EXIT_CODE:
                break

        if log_path is not None:
            log_dir = Path(log_path)
            log_dir.mkdir(parents=True, exist_ok=True)
            console_log = log_dir / "scenario_designer.log"
            console_log.write_text(console, encoding="utf-8")
            logging.info("Scenario Designer console output: %s", console_log)

        if result.returncode == LICENSE_EXIT_CODE:
            raise RuntimeError(
                "No Scenario Designer license available. "
                "Check the tool's logs for more details."
            )
        engine_errors = [
            match.group(1)
            for match in map(ERROR_LOG_LINE.match, (result.stderr or "").splitlines())
            if match
        ]
        if engine_errors:
            logging.warning("Scenario Designer errors:\n%s", "\n".join(engine_errors))
        if result.returncode != 0 or not traces_csv.exists():
            raise RuntimeError(
                "Scenario Designer trace could not be generated. "
                "Check the tool's logs for more details."
                + "".join(f"\n{error}" for error in engine_errors)
            )

        logging.info("Scenario Designer entity traces: %s", traces_csv)
        output_spec = csv2osi(traces_csv, Path(osc_path), osi_output_spec, rate)
        # Scenario Designer can produce a trace although actions failed, so the
        # errors are passed on with the output channel specification.
        if engine_errors:
            output_spec = ChannelSpecification(
                path=output_spec.path,
                message_type=output_spec.message_type,
                topic=output_spec.topic,
                metadata={
                    **dict(output_spec.metadata),
                    OSC_ENGINE_ERRORS_METADATA_KEY: "\n".join(engine_errors),
                },
            )
        logging.info("Output trace specification: %s", output_spec)
        return output_spec
