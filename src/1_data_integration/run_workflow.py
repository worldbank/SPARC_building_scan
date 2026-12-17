#!/usr/bin/env python3
"""Prepare, download, build, and height-enrich best-available footprints."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from city_workspace import LOG_FILENAME, add_data_root_arg, enable_logging, resolve_data_root, run_step, slugify  # noqa: E402


SCRIPTS = Path(__file__).resolve().parent


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--city-name", required=True)
    parser.add_argument("--country", default="")
    parser.add_argument("--city-slug")
    parser.add_argument("--aoi", required=True)
    parser.add_argument("--aoi-layer")
    parser.add_argument("--analysis-crs")
    parser.add_argument("--overture-cli")
    parser.add_argument(
        "--overture-release",
        help="Overture release to download, e.g. 2026-11-18.0 (default: latest)",
    )
    parser.add_argument("--skip-overture", action="store_true")
    parser.add_argument("--skip-3d-globfp", action="store_true")
    parser.add_argument(
        "--skip-raster-heights", action="store_true",
        help="Do not acquire or attach Google 2.5D, TEMPO, or GBA.Height",
    )
    parser.add_argument("--skip-google-height", action="store_true")
    parser.add_argument("--skip-tempo-height", action="store_true")
    parser.add_argument("--skip-gba-height", action="store_true")
    parser.add_argument(
        "--download-tempo", action="store_true",
        help="Download TEMPO COGs; default is cloud streaming",
    )
    parser.add_argument("--google-presence-threshold", type=float, default=0.5)
    parser.add_argument("--tempo-density-threshold", type=float, default=0.001)
    parser.add_argument("--force", action="store_true")
    add_data_root_arg(parser)
    args = parser.parse_args()
    slug = args.city_slug or slugify(args.city_name)
    data_root = resolve_data_root(args.data_root)
    enable_logging(data_root / slug / LOG_FILENAME)
    common = ["--data-root", str(data_root)]
    force = ["--force"] if args.force else []

    prepare = [
        sys.executable, str(SCRIPTS / "prepare_city.py"),
        "--city-name", args.city_name, "--country", args.country,
        "--city-slug", slug, "--aoi", str(Path(args.aoi).resolve()), *common,
    ]
    for flag, value in [("--aoi-layer", args.aoi_layer), ("--analysis-crs", args.analysis_crs)]:
        if value:
            prepare.extend([flag, value])
    run_step(prepare)

    if not args.skip_overture:
        command = [sys.executable, str(SCRIPTS / "download_overture.py"), "--city", slug, *common, *force]
        if args.overture_cli:
            command.extend(["--overture-cli", args.overture_cli])
        if args.overture_release:
            command.extend(["--release", args.overture_release])
        run_step(command)

    if not args.skip_3d_globfp:
        run_step([sys.executable, str(SCRIPTS / "download_3d_globfp.py"), "--city", slug, *common, *force])

    run_step([sys.executable, str(SCRIPTS / "build_integrated_footprints.py"), "--city", slug, *common, *force])

    if not args.skip_raster_heights:
        command = [sys.executable, str(SCRIPTS / "acquire_height_sources.py"), "--city", slug, *common]
        for enabled, flag in [
            (args.skip_google_height, "--skip-google"),
            (args.skip_tempo_height, "--skip-tempo"),
            (args.skip_gba_height, "--skip-gba"),
            (args.download_tempo, "--download-tempo"),
            (args.force, "--force"),
        ]:
            if enabled:
                command.append(flag)
        run_step(command)
        run_step([
            sys.executable, str(SCRIPTS / "enrich_raster_heights.py"), "--city", slug, *common, *force,
            "--google-presence-threshold", str(args.google_presence_threshold),
            "--tempo-density-threshold", str(args.tempo_density_threshold),
        ])
    print(f"\n--- run_workflow.py: finished ---\nFinished: {data_root / slug / 'outputs'}")


if __name__ == "__main__":
    main()
