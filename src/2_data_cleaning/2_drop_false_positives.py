#!/usr/bin/env python3
"""Drop conservative false positives from one city's GEE-enriched, outlier-scored
building footprints.

A feature is dropped when it matches Rule A (AlphaEarth outlier with weak or
non-built Dynamic World support, no high Google 2.5D presence, and non-high
geometry confidence) or Rule B (low Google 2.5D presence on a footprint that
could have been seen by the Google 2.5D image), unless it is protected: an OSM
footprint dated after the Google 2.5D image, or a footprint with strong Dynamic
World "built" support.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import geopandas as gpd
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from city_workspace import add_data_root_arg, enable_logging, load_city, resolve_data_root, skip_existing  # noqa: E402


# Date of the Google Open Buildings 2.5D image (2023-06-30) -- the single
# reference date for both the recency safeguard and Rule B. A footprint mapped
# after it cannot be expected to appear in that image.
GOOGLE25D_DATE = pd.Timestamp("2023-06-30", tz="UTC")
# Dynamic World "built" probability at/above which a footprint is protected; below
# it, "built" support counts as weak in Rule A. Dynamic World is 10 m and an
# annual mean, so small buildings rarely reach high "built" probabilities.
STRONG_BUILT_PROBABILITY = 0.30
GOOGLE25D_LOW_PRESENCE = 0.10  # Rule B: presence at/below this is "Google sees no building"
GOOGLE25D_HIGH_PRESENCE = 0.50  # Rule A: presence at/above this supports the building (same cut as step 1 height gating)
# Rule A: minimum Isolation Forest score (higher = more anomalous; outliers
# score > 0). Footprints just past the 5% outlier cut flip between runs, so
# only clear outliers count.
OUTLIER_SCORE_MARGIN = 0.025


def apply_screening(gdf: gpd.GeoDataFrame) -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]:
    date = pd.to_datetime(gdf["footprint_date"], errors="coerce", utc=True)
    is_osm = gdf["geometry_source"].astype(str).eq("OpenStreetMap")
    dw_class = gdf["dw_top_class_name"].astype(str).str.lower()
    dw_probability = pd.to_numeric(gdf["dw_top_probability"], errors="coerce")
    outlier_score = pd.to_numeric(gdf["isolation_forest_score"], errors="coerce")
    alpha_outlier = gdf["isolation_forest_outlier"].fillna(False).astype(bool) & (
        outlier_score >= OUTLIER_SCORE_MARGIN
    )
    geometry_confidence = gdf["geometry_confidence"].astype(str).str.lower()
    presence = pd.to_numeric(gdf["google_building_presence"], errors="coerce")

    # Safeguards: never drop an OSM footprint dated after the Google 2.5D image
    # (Overture's update_time is not a capture date for ML-derived footprints,
    # so only OSM dates are trusted here), and never drop a footprint with
    # strong Dynamic World "built" support.
    recent_osm = is_osm & (date > GOOGLE25D_DATE)
    strong_built = (dw_class == "built") & (dw_probability.fillna(0) >= STRONG_BUILT_PROBABILITY)
    protected = recent_osm | strong_built

    # Rule A: clear AlphaEarth outlier (score >= margin) + weak/non-built Dynamic World + no high Google
    # presence + non-high geometry confidence. A footprint with no Google
    # coverage has no presence support, so it can still match.
    weak_or_non_built = (dw_class != "built") | dw_probability.isna() | (dw_probability < STRONG_BUILT_PROBABILITY)
    no_presence_support = ~(presence >= GOOGLE25D_HIGH_PRESENCE)
    rule_a = alpha_outlier & weak_or_non_built & no_presence_support & (geometry_confidence != "high")

    # Rule B: low Google 2.5D presence (max over the footprint) on a footprint
    # dated on/before the Google image, or undated (ML-derived Overture
    # footprints). Footprints with no Google coverage are not tested.
    rule_b = (presence <= GOOGLE25D_LOW_PRESENCE) & (date.isna() | (date <= GOOGLE25D_DATE))

    drop_mask = (~protected) & (rule_a | rule_b)
    reason = pd.Series("", index=gdf.index, dtype=object)
    reason[drop_mask & rule_a & rule_b] = "rule_a rule_b"
    reason[drop_mask & rule_a & ~rule_b] = "rule_a"
    reason[drop_mask & ~rule_a & rule_b] = "rule_b"

    screened = gdf.loc[~drop_mask].copy()
    dropped = gdf.loc[drop_mask].copy()
    dropped["drop_reason"] = reason[drop_mask]
    print(f"Protected: recent OSM {int(recent_osm.sum()):,}, strong built {int(strong_built.sum()):,}")
    print(f"Rule A matches: {int(rule_a.sum()):,} | Rule B matches: {int(rule_b.sum()):,} "
          f"(no Google presence: {int(presence.isna().sum()):,})")
    print(f"False positives dropped: {int(drop_mask.sum()):,} / {len(gdf):,}")
    print(f"Buildings retained: {len(screened):,}")
    return screened, dropped


def run(city, args) -> None:
    input_gpkg = city.sources_dir / "gee" / "outlier_results" / f"{city.slug}_buildings_if_tsne.gpkg"
    if not input_gpkg.exists():
        raise FileNotFoundError(f"{input_gpkg} not found. Run 1_detect_outliers.py first.")
    output_dir = city.sources_dir / "cleaning"
    output_gpkg = output_dir / f"{city.slug}_screened.gpkg"
    if skip_existing(output_gpkg, args.force, [input_gpkg]):
        return
    output_dir.mkdir(parents=True, exist_ok=True)
    output_gpkg.unlink(missing_ok=True)

    gdf = gpd.read_file(input_gpkg, layer=f"{city.slug}_buildings_if_tsne")
    print(f"Buildings loaded: {len(gdf):,}")
    screened, dropped = apply_screening(gdf)
    dropped.to_file(output_gpkg, layer=f"{city.slug}_dropped", driver="GPKG")
    # Screened layer written last so the file's timestamp marks a complete write.
    screened.to_file(output_gpkg, layer=f"{city.slug}_screened", driver="GPKG")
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
