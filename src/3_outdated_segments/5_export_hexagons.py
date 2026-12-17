#!/usr/bin/env python3
"""Write the per-hexagon deliverable for one city: outputs/hexagons.gpkg.

One row per segment from outputs/outdated_segments.gpkg (the H3 hexagons
passed to step 3 with --segments), with all of its outdated-segment columns
plus building growth and height statistics computed from the cleaned
buildings (the "buildings_wsf" layer of best_available_footprints_cleaned.gpkg).
Reprojected to WGS84.

Statistics (buildings are assigned to a hexagon by step 3's segment_id):
- n_new_10y / n_new_5y: buildings whose WSF year (rounded down to a whole
  year) falls in the last 10 / 5 calendar years up to the WSF release's end
  year; n_no_year: buildings with no WSF year.
- cagr_*: compound annual growth of buildings with a WSF year,
  (known / base) ** (1 / years) - 1, where base = buildings that predate the
  period; NaN when base < MIN_BASE.
- pct_new_*: share of buildings with a WSF year that are new in the period.
- new_per_km2_*: new buildings per km^2 of hexagon area.
- mean/median_height_m: best available building height (height_best_m);
  NaN when fewer than MIN_HEIGHT_N buildings have a height.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from city_workspace import add_data_root_arg, enable_logging, load_city, resolve_data_root, skip_existing  # noqa: E402


OUTPUT_NAME = "hexagons.gpkg"
OUTPUT_LAYER = "hexagons"
OUTPUT_CRS = "EPSG:4326"
PERIODS = {"10y": 10, "5y": 5}  # label -> number of whole calendar years, ending at the WSF end year
MIN_BASE = 10  # buildings predating a period needed for a growth rate
MIN_HEIGHT_N = 5  # buildings with a height needed for mean/median height
EPOCH1_YEAR = 2016.5  # WSF epoch 1 = built-up by 2016-07-01; +0.5 year per epoch

# Internal columns left out of the shared file: thresholds and period years are
# the same on every row (documented with the deliverable instead), and
# baseline_epoch / n_height duplicate baseline_year / pct_with_height.
DROP_COLUMNS = [
    "baseline_epoch", "n_height",
    "change_pct_threshold", "change_abs_m2_threshold", "min_building_count",
    "density_threshold_per_km2", "density_threshold_rule",
    "period_end_year", "period_start_10y", "period_start_5y",
]
# Output order; any other column carried over from the segments file follows these.
COLUMN_ORDER = [
    "segment_id", "h3", "building_count", "building_density_per_km2", "density_class",
    "n_new_10y", "n_new_5y", "pct_new_10y", "pct_new_5y", "cagr_10y", "cagr_5y",
    "new_per_km2_10y", "new_per_km2_5y", "n_no_year", "pct_no_year",
    "mean_height_m", "median_height_m", "pct_with_height",
    "baseline_year", "current_settled_m2", "baseline_settled_m2", "change_abs_m2", "change_pct",
    "outdated", "review", "area_km2",
]


def wsf_end_year(wsf_json: Path) -> int:
    """Last whole calendar year covered by the WSF release used in step 3."""
    last_epoch = json.loads(wsf_json.read_text()).get("last_epoch") if wsf_json.exists() else None
    if not last_epoch:
        raise ValueError(f"No last_epoch in {wsf_json}; rerun 0_download_wsf.py")
    return math.floor(EPOCH1_YEAR + (last_epoch - 1) / 2)


def hexagon_stats(buildings: pd.DataFrame, area_km2: pd.Series, end_year: int) -> pd.DataFrame:
    """Per-segment statistics, indexed by segment_id (aligned to area_km2's index)."""
    year = np.floor(pd.to_numeric(buildings["wsf_year"], errors="coerce"))
    frame = pd.DataFrame({
        "segment_id": buildings["segment_id"],
        "no_year": year.isna(),
        "height_m": pd.to_numeric(buildings["height_best_m"], errors="coerce"),
    })
    starts = {label: end_year - years + 1 for label, years in PERIODS.items()}
    for label, start in starts.items():
        frame[f"new_{label}"] = year >= start  # NaN year -> False
    grouped = frame.dropna(subset=["segment_id"]).groupby("segment_id")
    stats = grouped.agg(
        n_buildings=("no_year", "size"),
        n_no_year=("no_year", "sum"),
        **{f"n_new_{label}": (f"new_{label}", "sum") for label in PERIODS},
        mean_height_m=("height_m", "mean"),
        median_height_m=("height_m", "median"),
        n_height=("height_m", "count"),
    ).reindex(area_km2.index)

    counts = ["n_buildings", "n_no_year", "n_height"] + [f"n_new_{label}" for label in PERIODS]
    stats[counts] = stats[counts].fillna(0).astype("int64")
    stats["area_km2"] = area_km2
    occupied = stats["n_buildings"] > 0
    known = stats["n_buildings"] - stats["n_no_year"]
    stats["pct_no_year"] = (stats["n_no_year"] / stats["n_buildings"]).where(occupied)
    for label, years in PERIODS.items():
        new = stats[f"n_new_{label}"]
        base = known - new
        with np.errstate(divide="ignore", invalid="ignore"):
            stats[f"cagr_{label}"] = ((known / base) ** (1 / years) - 1).where(base >= MIN_BASE)
        stats[f"pct_new_{label}"] = (new / known).where(known > 0)
        stats[f"new_per_km2_{label}"] = new / stats["area_km2"]
    stats["pct_with_height"] = (stats["n_height"] / stats["n_buildings"]).where(occupied)
    too_few = stats["n_height"] < MIN_HEIGHT_N
    stats.loc[too_few, ["mean_height_m", "median_height_m"]] = np.nan
    stats["period_end_year"] = end_year
    for label in PERIODS:
        stats[f"period_start_{label}"] = starts[label]
    return stats


def run(city, args) -> None:
    segments_gpkg = city.outputs_dir / "outdated_segments.gpkg"
    buildings_gpkg = city.outputs_dir / "best_available_footprints_cleaned.gpkg"
    wsf_json = city.sources_dir / "wsf" / f"{city.slug}_wsf.json"
    output_gpkg = city.outputs_dir / OUTPUT_NAME
    for path in (segments_gpkg, buildings_gpkg):
        if not path.exists():
            raise FileNotFoundError(f"{path} not found. Run the earlier step 3 stages first.")
    if skip_existing(output_gpkg, args.force, [segments_gpkg, buildings_gpkg, wsf_json]):
        return

    segments = gpd.read_file(segments_gpkg, layer="outdated_segments")
    buildings = gpd.read_file(
        buildings_gpkg, layer="buildings_wsf", ignore_geometry=True,
        columns=["segment_id", "wsf_year", "height_best_m"],
    )
    end_year = wsf_end_year(wsf_json)
    print(f"Hexagons: {len(segments):,} | buildings: {len(buildings):,} | WSF end year: {end_year}")

    # Area in the projected analysis CRS (segments are stored in it).
    area_km2 = pd.Series(segments.geometry.area.to_numpy() / 1e6, index=segments["segment_id"].to_numpy())
    stats = hexagon_stats(buildings, area_km2, end_year)

    # building_count / building_density_per_km2 from stage 3 count the same
    # buildings; keep those and drop the duplicates computed here.
    mismatch = int((stats["n_buildings"].to_numpy() != segments["building_count"].to_numpy()).sum())
    if mismatch:
        print(f"WARNING: building counts differ from outdated_segments for {mismatch} hexagon(s)")
    stats = stats.drop(columns=["n_buildings"])
    hexagons = segments.merge(stats, left_on="segment_id", right_index=True, how="left").to_crs(OUTPUT_CRS)
    end_year = int(stats["period_end_year"].iloc[0])
    starts = {label: int(stats[f"period_start_{label}"].iloc[0]) for label in PERIODS}
    hexagons = hexagons.drop(columns=DROP_COLUMNS, errors="ignore")
    ordered = [c for c in COLUMN_ORDER if c in hexagons.columns]
    rest = [c for c in hexagons.columns if c not in ordered and c != "geometry"]
    hexagons = hexagons[ordered + rest + ["geometry"]]

    output_gpkg.unlink(missing_ok=True)
    hexagons.to_file(output_gpkg, layer=OUTPUT_LAYER, driver="GPKG")
    print(f"Hexagons with a 10y growth rate: {int(hexagons['cagr_10y'].notna().sum()):,} | "
          f"with a mean height: {int(hexagons['mean_height_m'].notna().sum()):,}")
    print(f"Periods: 10y {starts['10y']}-{end_year}, 5y {starts['5y']}-{end_year} | columns: {len(hexagons.columns) - 1}")
    print(f"Saved: {output_gpkg} (layer: {OUTPUT_LAYER}, {OUTPUT_CRS})")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--city", required=True, help="Prepared city slug")
    parser.add_argument("--force", action="store_true")
    add_data_root_arg(parser)
    args = parser.parse_args()

    data_root = resolve_data_root(args.data_root)
    city = load_city(args.city, data_root)
    enable_logging(city.log_path)
    run(city, args)


if __name__ == "__main__":
    main()
