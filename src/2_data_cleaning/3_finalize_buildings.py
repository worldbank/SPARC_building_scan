#!/usr/bin/env python3
"""Compute 50m neighbor statistics for one city's screened building footprints.
Writes the pipeline's final output.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import geopandas as gpd
import pandas as pd
import shapely

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from city_workspace import add_data_root_arg, enable_logging, load_city, resolve_data_root, skip_existing  # noqa: E402


NEIGHBOR_DISTANCE_M = 50.0


def add_neighbor_stats(gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Per building: count, size (area_m2) and edge-to-edge distance stats of
    every other building within NEIGHBOR_DISTANCE_M."""
    if gdf.crs.is_geographic:
        gdf = gdf.to_crs(gdf.estimate_utm_crs())
    gdf = gdf.reset_index(drop=True)
    if "area_m2" not in gdf.columns:
        gdf["area_m2"] = gdf.geometry.area

    geometries = gdf.geometry.to_numpy()
    left, right = gdf.sindex.query(geometries, predicate="dwithin", distance=NEIGHBOR_DISTANCE_M)
    keep = left != right
    left, right = left[keep], right[keep]
    distance = shapely.distance(geometries[left], geometries[right])
    within = distance <= NEIGHBOR_DISTANCE_M
    pairs = pd.DataFrame({
        "i": left[within],
        "size": gdf["area_m2"].to_numpy()[right[within]],
        "dist": distance[within],
    })
    stats = pairs.groupby("i").agg(
        nn_size_mean=("size", "mean"), nn_size_min=("size", "min"), nn_size_max=("size", "max"),
        nn_edge_dist_mean_m=("dist", "mean"), nn_edge_dist_min_m=("dist", "min"),
        nn_edge_dist_max_m=("dist", "max"), nn_count_50m=("size", "size"),
    ).reindex(range(len(gdf)))
    for column in stats.columns:
        gdf[column] = stats[column].to_numpy()
    gdf["nn_count_50m"] = stats["nn_count_50m"].fillna(0).astype("int32").to_numpy()

    count = gdf["nn_count_50m"]
    print(f"Buildings with >=1 neighbor within 50m: {(count > 0).sum():,}")
    print(f"Buildings with no neighbor within 50m:  {(count == 0).sum():,}")
    return gdf


def run(city, args) -> None:
    input_gpkg = city.sources_dir / "cleaning" / f"{city.slug}_screened.gpkg"
    if not input_gpkg.exists():
        raise FileNotFoundError(f"{input_gpkg} not found. Run 2_drop_false_positives.py first.")
    output_gpkg = city.outputs_dir / "best_available_footprints_cleaned.gpkg"
    if skip_existing(output_gpkg, args.force, [input_gpkg]):
        return
    # Remove the old file entirely: step 3 adds a "buildings_wsf" layer to it,
    # which must not outlive the buildings it was computed from.
    output_gpkg.unlink(missing_ok=True)

    gdf = gpd.read_file(input_gpkg, layer=f"{city.slug}_screened")
    print(f"Buildings loaded: {len(gdf):,}")

    gdf = add_neighbor_stats(gdf)

    gdf.to_file(output_gpkg, layer="buildings", driver="GPKG")
    print(f"GeoPackage saved: {output_gpkg}")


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
