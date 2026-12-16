#!/usr/bin/env python3
"""Run the full improving_overture pipeline for one prepared city."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from city_workspace import LOG_FILENAME, add_data_root_arg, enable_logging, resolve_data_root, run_step, slugify  # noqa: E402


SCRIPTS = Path(__file__).resolve().parent


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--city", required=True, help="Prepared city slug")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--ee-project", help="Earth Engine Cloud project id")
    parser.add_argument("--skip-gee", action="store_true", help="Skip stage 0 (reuse existing GEE extraction)")
    add_data_root_arg(parser)
    args = parser.parse_args()

    data_root = resolve_data_root(args.data_root)
    args.city = slugify(args.city)
    enable_logging(data_root / args.city / LOG_FILENAME)

    if not args.skip_gee:
        command = [
            sys.executable, str(SCRIPTS / "0_get_gee_data.py"), "--city", args.city,
            "--data-root", str(data_root),
        ]
        if args.ee_project:
            command.extend(["--ee-project", args.ee_project])
        if args.force:
            command.append("--force")
        run_step(command)

    command = [
        sys.executable, str(SCRIPTS / "1_detect_outliers.py"), "--city", args.city,
        "--data-root", str(data_root),
    ]
    if args.force:
        command.append("--force")
    run_step(command)

    command = [
        sys.executable, str(SCRIPTS / "2_drop_false_positives.py"), "--city", args.city,
        "--data-root", str(data_root),
    ]
    if args.force:
        command.append("--force")
    run_step(command)

    command = [
        sys.executable, str(SCRIPTS / "3_finalize_buildings.py"), "--city", args.city,
        "--data-root", str(data_root),
    ]
    if args.force:
        command.append("--force")
    run_step(command)

    print(f"\n--- run_workflow.py: finished ---\nFinished: {data_root / args.city / 'outputs' / 'best_available_footprints_cleaned.gpkg'}")


if __name__ == "__main__":
    main()
