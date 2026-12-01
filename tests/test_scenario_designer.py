"""Tests for the AVL Scenario Designer tool wrapper without Scenario Designer.

The runner script, which needs Scenario Designer's Python API, is replaced by
a script that writes fixed entity traces.
"""

import sys

import pytest

from osi_utilities import ChannelSpecification, open_channel

import osc_validation.tools.scenario_designer as scenario_designer_module
from osc_validation.tools.metadata import OSC_ENGINE_ERRORS_METADATA_KEY
from osc_validation.tools.scenario_designer import ScenarioDesigner
from osc_validation.tools.scenario_designer_runner import LICENSE_EXIT_CODE

XOSC = """<?xml version="1.0" encoding="UTF-8"?>
<OpenSCENARIO>
  <Entities>
    <ScenarioObject name="Ego">
      <Vehicle name="osi_moving_object_vehicle_1" vehicleCategory="car">
        <BoundingBox>
          <Center x="1.4" y="0.0" z="0.75"/>
          <Dimensions width="1.8" length="4.5" height="1.5"/>
        </BoundingBox>
      </Vehicle>
    </ScenarioObject>
  </Entities>
</OpenSCENARIO>
"""

FAKE_RUNNER = """
import argparse
import os
import sys

parser = argparse.ArgumentParser()
parser.add_argument("--xosc", required=True)
parser.add_argument("--xodr")
parser.add_argument("--output", required=True)
args = parser.parse_args()
print("fake runner", args.xosc, args.xodr)
if args.xodr in ("engine error", "fail with engine error"):
    print("2026-12-01 12:00:00,000 INFO Scenario imported", file=sys.stderr)
    print("2026-12-01 12:00:00,100 ERROR Action failed to start", file=sys.stderr)
if args.xodr in ("fail", "fail with engine error"):
    sys.exit(1)
if args.xodr == "no license":
    sys.exit(LICENSE_EXIT_CODE)
if args.xodr == "license on retry" and not os.path.exists(args.output + ".tried"):
    open(args.output + ".tried", "w").close()
    sys.exit(LICENSE_EXIT_CODE)
with open(args.output, "w", encoding="utf-8") as csv_file:
    csv_file.write("entity_name,timestamp,x,y,z,heading,pitch,roll,speed,acceleration\\n")
    for step in range(11):
        csv_file.write(f"Ego,{step * 0.01},{step * 0.1},0,0,0,0,0,10,0\\n")
"""


@pytest.fixture
def fake_runner(tmp_path, monkeypatch):
    runner = tmp_path / "fake_runner.py"
    runner.write_text(
        f"LICENSE_EXIT_CODE = {LICENSE_EXIT_CODE}\n{FAKE_RUNNER}", encoding="utf-8"
    )
    monkeypatch.setattr(scenario_designer_module, "RUNNER_SCRIPT", runner)
    monkeypatch.setattr(ScenarioDesigner, "license_retry_delay", 0.0)
    return runner


def test_get_version_reads_release_of_installation(tmp_path):
    installation = tmp_path / "R2026.2" / "053"
    (installation / "bin").mkdir(parents=True)
    (installation / "bin" / "sdt_python.exe").touch()
    (installation / "etc" / "astlauncher").mkdir(parents=True)
    (installation / "etc" / "astlauncher" / "release.cfg").write_text(
        "***r2026.2\nscenario_designer v2026.2\n", encoding="utf-8"
    )

    tool = ScenarioDesigner(installation / "bin" / "sdt_python.exe")

    assert tool.get_version() == [
        "AVL Scenario Designer R2026.2",
        f"Installation: {installation.resolve()}",
    ]


def test_run_converts_runner_traces(tmp_path, fake_runner):
    xosc_path = tmp_path / "scenario.xosc"
    xosc_path.write_text(XOSC, encoding="utf-8")
    tool = ScenarioDesigner(sys.executable)

    output_spec = tool.run(
        osc_path=xosc_path,
        odr_path=tmp_path / "road.xodr",
        osi_output_spec=ChannelSpecification(
            path=tmp_path / "tool_trace.osi", message_type="SensorView"
        ),
        log_path=tmp_path,
        rate=0.05,
    )

    with open_channel(output_spec) as reader:
        messages = list(reader)
    assert len(messages) == 3
    ego = messages[-1].global_ground_truth.moving_object[0]
    assert ego.id.value == 1
    assert ego.base.position.x == pytest.approx(1.0 + 1.4)
    assert (tmp_path / "tool_trace_scenario_designer.csv").exists()
    log = (tmp_path / "scenario_designer.log").read_text(encoding="utf-8")
    assert "exit code: 0" in log
    assert "fake runner" in log
    assert OSC_ENGINE_ERRORS_METADATA_KEY not in output_spec.metadata


def test_run_raises_when_runner_fails(tmp_path, fake_runner):
    xosc_path = tmp_path / "scenario.xosc"
    xosc_path.write_text(XOSC, encoding="utf-8")
    tool = ScenarioDesigner(sys.executable)

    with pytest.raises(RuntimeError, match="could not be generated"):
        tool.run(
            osc_path=xosc_path,
            odr_path="fail",
            osi_output_spec=ChannelSpecification(
                path=tmp_path / "tool_trace.osi", message_type="SensorView"
            ),
            log_path=tmp_path,
        )

    log = (tmp_path / "scenario_designer.log").read_text(encoding="utf-8")
    assert "exit code: 1" in log


def test_run_retries_once_without_license(tmp_path, fake_runner):
    xosc_path = tmp_path / "scenario.xosc"
    xosc_path.write_text(XOSC, encoding="utf-8")
    tool = ScenarioDesigner(sys.executable)

    tool.run(
        osc_path=xosc_path,
        odr_path="license on retry",
        osi_output_spec=ChannelSpecification(
            path=tmp_path / "tool_trace.osi", message_type="SensorView"
        ),
        log_path=tmp_path,
    )

    log = (tmp_path / "scenario_designer.log").read_text(encoding="utf-8")
    assert f"exit code: {LICENSE_EXIT_CODE}" in log
    assert "exit code: 0" in log


def test_run_raises_without_license(tmp_path, fake_runner):
    xosc_path = tmp_path / "scenario.xosc"
    xosc_path.write_text(XOSC, encoding="utf-8")
    tool = ScenarioDesigner(sys.executable)

    with pytest.raises(RuntimeError, match="No Scenario Designer license"):
        tool.run(
            osc_path=xosc_path,
            odr_path="no license",
            osi_output_spec=ChannelSpecification(
                path=tmp_path / "tool_trace.osi", message_type="SensorView"
            ),
            log_path=tmp_path,
        )

    log = (tmp_path / "scenario_designer.log").read_text(encoding="utf-8")
    assert log.count(f"exit code: {LICENSE_EXIT_CODE}") == 2


def test_run_reports_engine_errors(tmp_path, fake_runner):
    xosc_path = tmp_path / "scenario.xosc"
    xosc_path.write_text(XOSC, encoding="utf-8")
    tool = ScenarioDesigner(sys.executable)

    output_spec = tool.run(
        osc_path=xosc_path,
        odr_path="engine error",
        osi_output_spec=ChannelSpecification(
            path=tmp_path / "tool_trace.osi", message_type="SensorView"
        ),
        log_path=tmp_path,
    )

    assert (
        output_spec.metadata[OSC_ENGINE_ERRORS_METADATA_KEY]
        == "ERROR Action failed to start"
    )


def test_run_raises_with_engine_errors_when_runner_fails(tmp_path, fake_runner):
    xosc_path = tmp_path / "scenario.xosc"
    xosc_path.write_text(XOSC, encoding="utf-8")
    tool = ScenarioDesigner(sys.executable)

    with pytest.raises(RuntimeError, match="ERROR Action failed to start"):
        tool.run(
            osc_path=xosc_path,
            odr_path="fail with engine error",
            osi_output_spec=ChannelSpecification(
                path=tmp_path / "tool_trace.osi", message_type="SensorView"
            ),
            log_path=tmp_path,
        )
