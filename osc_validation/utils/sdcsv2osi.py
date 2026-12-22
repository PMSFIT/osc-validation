"""Converts the entity traces exported from AVL Scenario Designer into an OSI
SensorView or GroundTruth trace.

The traces are written by ``osc_validation/tools/scenario_designer_runner.py``
and contain the OpenSCENARIO reference point (rear axle projected onto the
ground) of every entity. OSI positions refer to the bounding box center, so the
bounding boxes and vehicle categories are taken from the simulated
OpenSCENARIO file."""

import bisect
import csv
import itertools
import logging
import math
import re
from dataclasses import dataclass
from pathlib import Path

from lxml import etree
from osi3 import (
    osi_groundtruth_pb2,
    osi_object_pb2,
    osi_sensorview_pb2,
    osi_version_pb2,
)
from osi_utilities import ChannelSpecification, MessageType, open_channel_writer

from osc_validation.utils.utils import rotatePointZYX

VehicleType = osi_object_pb2.MovingObject.VehicleClassification

OSC_CATEGORY_TO_OSI_VEHICLE_TYPE = {
    "car": VehicleType.TYPE_MEDIUM_CAR,
    "van": VehicleType.TYPE_DELIVERY_VAN,
    "truck": VehicleType.TYPE_HEAVY_TRUCK,
    "trailer": VehicleType.TYPE_TRAILER,
    "semitrailer": VehicleType.TYPE_SEMITRAILER,
    "bus": VehicleType.TYPE_BUS,
    "motorbike": VehicleType.TYPE_MOTORBIKE,
    "bicycle": VehicleType.TYPE_BICYCLE,
    "train": VehicleType.TYPE_TRAIN,
    "tram": VehicleType.TYPE_TRAM,
}

# Vehicle names written by osi2osc carry the id of the reference moving object.
OSI2OSC_VEHICLE_NAME = re.compile(r"osi_moving_object_vehicle_(\d+)$")

TRACE_COLUMNS = ["timestamp", "x", "y", "z", "heading", "pitch", "roll", "speed"]
TIME_TOLERANCE = 1e-6  # seconds


@dataclass
class ScenarioVehicle:
    """Geometry and classification of an OpenSCENARIO ScenarioObject."""

    entity_name: str
    vehicle_name: str
    vehicle_type: int
    center: tuple[float, float, float]
    dimensions: tuple[float, float, float]  # length, width, height


def read_scenario_vehicles(osc_path: Path) -> list[ScenarioVehicle]:
    """Read the entities of an OpenSCENARIO XML file in file order.

    Only inline Vehicle definitions are supported, as written by osi2osc.
    Attribute values may reference global parameters (``$name``).
    """
    root = etree.parse(str(osc_path)).getroot()
    parameters = {
        declaration.get("name"): declaration.get("value")
        for declaration in root.iterfind("ParameterDeclarations/ParameterDeclaration")
    }

    def number(element, attribute: str) -> float:
        value = element.get(attribute, "")
        if value.startswith("$"):
            value = parameters.get(value[1:], value)
        return float(value)

    vehicles = []
    for scenario_object in root.iterfind("Entities/ScenarioObject"):
        name = scenario_object.get("name")
        vehicle = scenario_object.find("Vehicle")
        center = scenario_object.find("Vehicle/BoundingBox/Center")
        dimensions = scenario_object.find("Vehicle/BoundingBox/Dimensions")
        if vehicle is None or center is None or dimensions is None:
            raise ValueError(
                f"Entity '{name}' in {osc_path} is not an inline Vehicle with a "
                "BoundingBox. Only inline Vehicle entities are supported."
            )
        try:
            vehicles.append(
                ScenarioVehicle(
                    entity_name=name,
                    vehicle_name=vehicle.get("name", ""),
                    vehicle_type=OSC_CATEGORY_TO_OSI_VEHICLE_TYPE.get(
                        vehicle.get("vehicleCategory"), VehicleType.TYPE_OTHER
                    ),
                    center=tuple(number(center, axis) for axis in ("x", "y", "z")),
                    dimensions=tuple(
                        number(dimensions, size)
                        for size in ("length", "width", "height")
                    ),
                )
            )
        except ValueError as error:
            raise ValueError(
                f"Cannot read the bounding box of entity '{name}' in {osc_path}: {error}"
            ) from error
    return vehicles


def assign_object_ids(vehicles: list[ScenarioVehicle]) -> dict[str, int]:
    """Map entity names to OSI moving object ids.

    Vehicles named by osi2osc keep the id of their reference object, all other
    entities get the lowest unused ids starting at 1, in file order.
    """
    ids = {}
    for vehicle in vehicles:
        match = OSI2OSC_VEHICLE_NAME.match(vehicle.vehicle_name)
        if match and int(match.group(1)) not in ids.values():
            ids[vehicle.entity_name] = int(match.group(1))
    used_ids = set(ids.values())
    candidates = itertools.count(1)
    for vehicle in vehicles:
        if vehicle.entity_name not in ids:
            ids[vehicle.entity_name] = next(i for i in candidates if i not in used_ids)
    return ids


def _normalize_angle(angle: float) -> float:
    return (angle + math.pi) % (2 * math.pi) - math.pi


class EntityTrace:
    """Samples (``TRACE_COLUMNS``) of one entity, sorted by time."""

    def __init__(self, samples: list[tuple[float, ...]]):
        self.samples = sorted(samples, key=lambda sample: sample[0])
        self.times = [sample[0] for sample in self.samples]

    def at(self, timestamp: float) -> tuple[float, ...] | None:
        """Linearly interpolate the sample at the given time.

        Angles are interpolated along the shorter arc and normalized to
        [-pi, pi). Returns ``None`` outside the time range of the samples.
        """
        if not (
            self.times[0] - TIME_TOLERANCE
            <= timestamp
            <= self.times[-1] + TIME_TOLERANCE
        ):
            return None
        i = bisect.bisect_right(self.times, timestamp)
        before = self.samples[max(i - 1, 0)]
        after = self.samples[min(i, len(self.samples) - 1)]
        span = after[0] - before[0]
        weight = min(max((timestamp - before[0]) / span, 0.0), 1.0) if span else 0.0

        def linear(a, b):
            return a + weight * (b - a)

        def angular(a, b):
            return _normalize_angle(a + weight * _normalize_angle(b - a))

        x, y, z = map(linear, before[1:4], after[1:4])
        heading, pitch, roll = map(angular, before[4:7], after[4:7])
        return (timestamp, x, y, z, heading, pitch, roll, linear(before[7], after[7]))


def read_traces(csv_path: Path) -> dict[str, EntityTrace]:
    """Read the traces of all entities in the CSV file."""
    samples = {}
    with open(csv_path, newline="", encoding="utf-8") as csv_file:
        for row in csv.DictReader(csv_file):
            samples.setdefault(row["entity_name"], []).append(
                tuple(float(row[column]) for column in TRACE_COLUMNS)
            )
    return {
        name: EntityTrace(entity_samples) for name, entity_samples in samples.items()
    }


def _set_timestamp(osi_timestamp, timestamp: float):
    osi_timestamp.seconds, osi_timestamp.nanos = divmod(
        round(timestamp * 1e9), 1_000_000_000
    )


def _add_moving_object(ground_truth, object_id: int, vehicle, sample):
    _, x, y, z, heading, pitch, roll, speed = sample
    moving_object = ground_truth.moving_object.add()
    moving_object.id.value = object_id
    moving_object.type = osi_object_pb2.MovingObject.TYPE_VEHICLE
    moving_object.vehicle_classification.type = vehicle.vehicle_type

    base = moving_object.base
    base.dimension.length, base.dimension.width, base.dimension.height = (
        vehicle.dimensions
    )
    # Move from the OpenSCENARIO reference point to the bounding box center.
    dx, dy, dz = rotatePointZYX(*vehicle.center, heading, pitch, roll)
    base.position.x, base.position.y, base.position.z = x + dx, y + dy, z + dz
    base.orientation.yaw = heading
    base.orientation.pitch = pitch
    base.orientation.roll = roll
    # Scenario Designer reports the speed along the heading of the entity.
    base.velocity.x, base.velocity.y, base.velocity.z = rotatePointZYX(
        speed, 0.0, 0.0, heading, pitch, roll
    )

    bbcenter_to_rear = moving_object.vehicle_attributes.bbcenter_to_rear
    bbcenter_to_rear.x, bbcenter_to_rear.y, bbcenter_to_rear.z = (
        -c for c in vehicle.center
    )


def csv2osi(
    csv_path: Path,
    osc_path: Path,
    osi_output_spec: ChannelSpecification,
    rate: float,
) -> ChannelSpecification:
    """Convert Scenario Designer entity traces into an OSI trace.

    Args:
        csv_path (Path): Entity traces written by the Scenario Designer runner.
        osc_path (Path): The simulated OpenSCENARIO file.
        osi_output_spec (ChannelSpecification): Requested OSI output channel.
            Message type GroundTruth or SensorView (default).
        rate (float): Time step of the output trace in seconds. The traces are
            linearly interpolated at multiples of this step.

    Returns:
        ChannelSpecification: Specification of the written OSI channel.

    Raises:
        ValueError: If the traces are empty or do not match the scenario.
    """
    vehicles = read_scenario_vehicles(osc_path)
    object_ids = assign_object_ids(vehicles)
    traces = read_traces(csv_path)
    if not traces:
        raise ValueError(f"No entity samples in {csv_path}")
    unknown_entities = set(traces) - set(object_ids)
    if unknown_entities:
        raise ValueError(
            f"Entities {sorted(unknown_entities)} in {csv_path} are not defined in {osc_path}"
        )
    for vehicle in vehicles:
        if vehicle.entity_name not in traces:
            logging.warning("No samples for entity '%s'", vehicle.entity_name)
    # osi2osc names the host vehicle Ego; otherwise use the first entity.
    host_name = "Ego" if "Ego" in object_ids else vehicles[0].entity_name
    host_vehicle_id = object_ids[host_name]

    start = min(trace.times[0] for trace in traces.values())
    end = max(trace.times[-1] for trace in traces.values())
    first_step = math.ceil((start - TIME_TOLERANCE) / rate)
    last_step = math.floor((end + TIME_TOLERANCE) / rate)

    version = osi_version_pb2.DESCRIPTOR.GetOptions().Extensions[
        osi_version_pb2.current_interface_version
    ]
    write_ground_truth = osi_output_spec.message_type == MessageType.GROUND_TRUTH

    with open_channel_writer(osi_output_spec) as writer:
        for step in range(first_step, last_step + 1):
            timestamp = step * rate
            ground_truth = osi_groundtruth_pb2.GroundTruth()
            ground_truth.version.CopyFrom(version)
            _set_timestamp(ground_truth.timestamp, timestamp)
            ground_truth.host_vehicle_id.value = host_vehicle_id
            for vehicle in vehicles:
                trace = traces.get(vehicle.entity_name)
                sample = trace.at(timestamp) if trace is not None else None
                if sample is not None:
                    _add_moving_object(
                        ground_truth,
                        object_ids[vehicle.entity_name],
                        vehicle,
                        sample,
                    )

            if write_ground_truth:
                writer.write_message(ground_truth)
                continue
            sensor_view = osi_sensorview_pb2.SensorView()
            sensor_view.version.CopyFrom(version)
            sensor_view.sensor_id.value = 10000
            sensor_view.mounting_position.position.x = 0
            sensor_view.mounting_position.position.y = 0
            sensor_view.mounting_position.position.z = 0
            sensor_view.timestamp.CopyFrom(ground_truth.timestamp)
            sensor_view.host_vehicle_id.value = host_vehicle_id
            sensor_view.global_ground_truth.CopyFrom(ground_truth)
            writer.write_message(sensor_view)

    return writer.get_channel_specification()
