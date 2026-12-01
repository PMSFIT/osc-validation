"""Runner script for the AVL Scenario Designer tool wrapper.

This script is executed by Scenario Designer's own Python interpreter
(``sdt_python``), not by the validation suite. It may therefore only use the
standard library and Scenario Designer's ``sdt`` API:

    sdt_python scenario_designer_runner.py --xosc <scenario.xosc> --output <traces.csv> [--xodr <road.xodr>]

It imports the OpenSCENARIO XML file, simulates it and writes the traces of
all entities to a CSV file with the columns given in ``CSV_COLUMNS``.
Positions are the OpenSCENARIO reference points of the entities in world
coordinates; timestamps, speeds and accelerations are in SI units. For
diagnostics, it also prints when the actions of each entity ran.

The exit code is ``LICENSE_EXIT_CODE`` if no Scenario Designer license is
available, so the tool wrapper can tell this apart from other failures.
"""

import argparse
import csv
import sys

LICENSE_EXIT_CODE = 3

CSV_COLUMNS = [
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


def simulate(model) -> list[tuple]:
    """Simulate the model and return one CSV row per entity and timestamp."""
    # Scenario Designer returns (timestamp, entity, x, y, z, h, p, r, speed,
    # acceleration) tuples, ordered by timestamp.
    return [(row[1], row[0], *row[2:10]) for row in model.get_simulation_trace() or []]


def print_action_history(model) -> None:
    """Print when the actions of each entity ran in the last simulation."""
    # The history is only for diagnostics, so it must not fail the run.
    try:
        for actor, actions in model.get_simulation_history().items():
            for action in actions:
                for timespan in action.timespans:
                    print(f"Action '{action.name}' of {actor.name}: {timespan}")
    except Exception as error:
        print(f"No action history available: {error!r}", file=sys.stderr)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Simulate an OpenSCENARIO XML file with AVL Scenario Designer "
        "and write the entity traces to a CSV file."
    )
    parser.add_argument("--xosc", required=True, help="OpenSCENARIO XML file")
    parser.add_argument(
        "--xodr",
        default=None,
        help="OpenDRIVE file; replaces the road network referenced by the scenario",
    )
    parser.add_argument("--output", required=True, help="CSV file to write")
    parser.add_argument(
        "--engine",
        default="scn_engine",
        help="Simulation engine (default: scn_engine, Scenario Designer's own engine)",
    )
    args = parser.parse_args(argv)

    # The license is checked out when the API is imported.
    try:
        import sdt.project
        import sdt.scn
    except Exception as error:
        if type(error).__name__ != "LicenseMissing":
            raise
        print(f"No Scenario Designer license available: {error}", file=sys.stderr)
        return LICENSE_EXIT_CODE

    project = sdt.project.create_project()
    status, model = sdt.scn.import_osc(project, args.xosc)
    print(f"Import: {status.message or 'OK'}")
    if not status.success:
        return 1

    if args.xodr:
        model.settings.road_file = args.xodr
    for message in model.get_dc_messages(error=True, warning=True):
        print(f"Data check: {message}")
    if not model.is_valid:
        print("Scenario Designer reports the scenario as invalid.", file=sys.stderr)
        return 1

    # The simulation engine is an application-wide Scenario Designer preference,
    # so it is only changed for this run. Releases without this property simulate
    # with the engine selected in the preferences.
    previous_engine = getattr(model, "simulation_engine", None)
    switch_engine = previous_engine is not None and previous_engine != args.engine
    if switch_engine:
        model.simulation_engine = args.engine
    engine = args.engine if previous_engine is not None else "from preferences"
    try:
        rows = simulate(model)
        print_action_history(model)
    finally:
        if switch_engine:
            model.simulation_engine = previous_engine

    with open(args.output, "w", newline="", encoding="utf-8") as csv_file:
        writer = csv.writer(csv_file)
        writer.writerow(CSV_COLUMNS)
        writer.writerows(rows)

    entities = sorted({row[0] for row in rows})
    print(
        f"Simulated with engine '{engine}': {len(rows)} samples of "
        f"{len(entities)} entities {entities} written to {args.output}"
    )
    return 0 if rows else 1


if __name__ == "__main__":
    sys.exit(main())
