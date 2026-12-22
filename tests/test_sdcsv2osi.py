"""Tests for the conversion of Scenario Designer entity traces into OSI."""

import csv
import math

import pytest

from osi3 import osi_object_pb2
from osi_utilities import ChannelSpecification, open_channel

from osc_validation.utils.sdcsv2osi import (
    EntityTrace,
    assign_object_ids,
    csv2osi,
    read_scenario_vehicles,
)

XOSC = """<?xml version="1.0" encoding="UTF-8"?>
<OpenSCENARIO>
  <FileHeader author="test" date="2026-01-01T00:00:00" description="" revMajor="1" revMinor="3"/>
  <ParameterDeclarations>
    <ParameterDeclaration name="TruckLength" parameterType="double" value="12.0"/>
  </ParameterDeclarations>
  <Entities>
    <ScenarioObject name="Ego">
      <Vehicle name="osi_moving_object_vehicle_7" vehicleCategory="car">
        <BoundingBox>
          <Center x="1.4" y="0.0" z="0.75"/>
          <Dimensions width="1.8" length="4.5" height="1.5"/>
        </BoundingBox>
      </Vehicle>
    </ScenarioObject>
    <ScenarioObject name="Truck">
      <Vehicle name="SomeTruck" vehicleCategory="truck">
        <BoundingBox>
          <Center x="4.0" y="0.0" z="1.5"/>
          <Dimensions width="2.5" length="$TruckLength" height="3.0"/>
        </BoundingBox>
      </Vehicle>
    </ScenarioObject>
  </Entities>
</OpenSCENARIO>
"""

CSV_HEADER = [
    "entity_name",
    "timestamp",
    "x",
    "y",
    "z",
    "heading",
    "pitch",
    "roll",
    "speed",
    "acceleration",
]


def _write_inputs(tmp_path, rows):
    xosc_path = tmp_path / "scenario.xosc"
    xosc_path.write_text(XOSC, encoding="utf-8")
    csv_path = tmp_path / "traces.csv"
    with open(csv_path, "w", newline="", encoding="utf-8") as csv_file:
        writer = csv.writer(csv_file)
        writer.writerow(CSV_HEADER)
        writer.writerows(rows)
    return csv_path, xosc_path


def _read_messages(path, message_type):
    with open_channel(
        ChannelSpecification(path=path, message_type=message_type)
    ) as reader:
        return list(reader)


def test_read_scenario_vehicles_resolves_parameters(tmp_path):
    _, xosc_path = _write_inputs(tmp_path, [])

    ego, truck = read_scenario_vehicles(xosc_path)

    assert ego.entity_name == "Ego"
    assert ego.center == (1.4, 0.0, 0.75)
    assert ego.dimensions == (4.5, 1.8, 1.5)
    assert (
        ego.vehicle_type
        == osi_object_pb2.MovingObject.VehicleClassification.TYPE_MEDIUM_CAR
    )
    assert truck.dimensions == (12.0, 2.5, 3.0)
    assert (
        truck.vehicle_type
        == osi_object_pb2.MovingObject.VehicleClassification.TYPE_HEAVY_TRUCK
    )


def test_read_scenario_vehicles_rejects_catalog_references(tmp_path):
    xosc_path = tmp_path / "catalog.xosc"
    xosc_path.write_text(
        "<OpenSCENARIO><Entities><ScenarioObject name='Ego'>"
        "<CatalogReference catalogName='Vehicles' entryName='car'/>"
        "</ScenarioObject></Entities></OpenSCENARIO>",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="inline Vehicle"):
        read_scenario_vehicles(xosc_path)


def test_assign_object_ids_keeps_osi2osc_ids(tmp_path):
    _, xosc_path = _write_inputs(tmp_path, [])

    ids = assign_object_ids(read_scenario_vehicles(xosc_path))

    assert ids == {"Ego": 7, "Truck": 1}


def test_entity_trace_interpolates_angles_on_shorter_arc():
    trace = EntityTrace(
        [
            (0.0, 0.0, 0.0, 0.0, 3.0, 0.0, 0.0, 10.0),
            (1.0, 10.0, 0.0, 0.0, -3.0, 0.0, 0.0, 20.0),
        ]
    )

    _, x, _, _, heading, _, _, speed = trace.at(0.25)

    assert x == pytest.approx(2.5)
    assert speed == pytest.approx(12.5)
    expected_heading = 3.0 + 0.25 * (2 * math.pi - 6.0)
    assert heading == pytest.approx(expected_heading)
    assert trace.at(-0.1) is None
    assert trace.at(1.1) is None


def test_csv2osi_resamples_and_moves_to_bounding_box_center(tmp_path):
    heading = math.pi / 2
    rows = [
        ("Ego", t / 100, 0.0, t / 10, 0.0, heading, 0.0, 0.0, 10.0, 0.0)
        for t in range(0, 101, 2)
    ] + [
        ("Truck", t / 100, 50.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
        for t in range(50, 101, 2)
    ]
    csv_path, xosc_path = _write_inputs(tmp_path, rows)
    output_path = tmp_path / "tool_trace.osi"

    csv2osi(
        csv_path,
        xosc_path,
        ChannelSpecification(path=output_path, message_type="SensorView"),
        rate=0.1,
    )

    messages = _read_messages(output_path, "SensorView")
    timestamps = [m.timestamp.seconds + m.timestamp.nanos * 1e-9 for m in messages]
    assert timestamps == pytest.approx([step / 10 for step in range(11)])
    assert all(m.host_vehicle_id.value == 7 for m in messages)
    assert all(m.sensor_id.value == 10000 for m in messages)

    first, last = messages[0].global_ground_truth, messages[-1].global_ground_truth
    assert [mo.id.value for mo in first.moving_object] == [7]
    assert [mo.id.value for mo in last.moving_object] == [7, 1]

    ego = last.moving_object[0]
    # Reference point (0, 10) plus the bounding box center (1.4, 0, 0.75)
    # rotated by the heading of pi/2.
    assert ego.base.position.x == pytest.approx(0.0)
    assert ego.base.position.y == pytest.approx(11.4)
    assert ego.base.position.z == pytest.approx(0.75)
    assert ego.base.orientation.yaw == pytest.approx(heading)
    assert ego.base.velocity.x == pytest.approx(0.0)
    assert ego.base.velocity.y == pytest.approx(10.0)
    assert ego.base.dimension.length == pytest.approx(4.5)
    assert ego.vehicle_attributes.bbcenter_to_rear.x == pytest.approx(-1.4)
    assert ego.type == osi_object_pb2.MovingObject.TYPE_VEHICLE


def test_csv2osi_writes_ground_truth(tmp_path):
    rows = [("Ego", t / 10, t, 0.0, 0.0, 0.0, 0.0, 0.0, 10.0, 0.0) for t in range(3)]
    csv_path, xosc_path = _write_inputs(tmp_path, rows)
    output_path = tmp_path / "tool_trace_gt.osi"

    csv2osi(
        csv_path,
        xosc_path,
        ChannelSpecification(path=output_path, message_type="GroundTruth"),
        rate=0.05,
    )

    messages = _read_messages(output_path, "GroundTruth")
    assert len(messages) == 5
    assert messages[1].moving_object[0].base.position.x == pytest.approx(0.5 + 1.4)


def test_csv2osi_rejects_unknown_entities(tmp_path):
    rows = [("Pedestrian", 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)]
    csv_path, xosc_path = _write_inputs(tmp_path, rows)

    with pytest.raises(ValueError, match="Pedestrian"):
        csv2osi(
            csv_path,
            xosc_path,
            ChannelSpecification(path=tmp_path / "out.osi", message_type="SensorView"),
            rate=0.05,
        )
