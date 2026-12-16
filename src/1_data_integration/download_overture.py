#!/usr/bin/env python3
"""Download an Overture building extract for one prepared city AOI."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from city_workspace import add_data_root_arg, enable_logging, load_city, resolve_data_root, skip_existing  # noqa: E402


WORKFLOW = Path(__file__).resolve().parents[1]


def find_cli() -> str | None:
    """overturemaps on PATH, else next to this interpreter (.venv/bin on
    Linux/macOS, .venv/Scripts on Windows), so an unactivated venv works."""
    found = shutil.which("overturemaps")
    if found:
        return found
    for name in ("overturemaps", "overturemaps.exe"):
        candidate = Path(sys.executable).parent / name
        if candidate.exists():
            return str(candidate)
    return None


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--city", required=True, help="Prepared city slug")
    parser.add_argument("--overture-cli", help="Path to the overturemaps executable")
    parser.add_argument("--release", help="Overture release, e.g. 2026-11-18.0 (default: latest)")
    parser.add_argument("--force", action="store_true")
    add_data_root_arg(parser)
    args = parser.parse_args()

    data_root = resolve_data_root(args.data_root)
    city = load_city(args.city, data_root)
    enable_logging(city.log_path)
    output = city.sources_dir / "overture_buildings.parquet"
    output.parent.mkdir(parents=True, exist_ok=True)
    release_path = city.sources_dir / "overture_release.json"
    previous_release = (
        json.loads(release_path.read_text()).get("release") if release_path.exists() else None
    )
    release_changed = bool(args.release) and args.release != previous_release
    if not release_changed and skip_existing(output, args.force, [city.inputs_dir / "aoi.parquet"]):
        return
    cli = args.overture_cli or find_cli()
    if not cli:
        raise FileNotFoundError(
            "The overturemaps executable was not found. Install requirements.txt "
            "or pass --overture-cli."
        )
    partial = output.with_name("overture_buildings.partial.parquet")
    if partial.exists():
        partial.unlink()
    bbox = ",".join(str(value) for value in city.metadata["bbox_wgs84"])
    command = [
        cli, "download", "--bbox", bbox, "-f", "geoparquet",
        "--type", "building", "-o", str(partial),
        "--connect_timeout", "60", "--request_timeout", "600",
    ]
    if args.release:
        command.extend(["--release", args.release])
    completed = subprocess.run(command, cwd=WORKFLOW, timeout=7200)
    if completed.returncode:
        raise SystemExit(completed.returncode)
    partial.replace(output)
    partial_state = partial.with_suffix(partial.suffix + ".state")
    release = args.release
    if partial_state.exists():
        state_path = output.with_suffix(output.suffix + ".state")
        partial_state.replace(state_path)
        release = release or json.loads(state_path.read_text()).get("last_release")
    release_path.write_text(json.dumps({"release": release, "bbox_wgs84": bbox}, indent=2) + "\n")
    print(f"Downloaded: {output} (Overture release {release})")


if __name__ == "__main__":
    main()
