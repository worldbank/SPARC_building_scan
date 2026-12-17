#!/usr/bin/env python3
"""Write the external building footprint deliverable for one city.

Reads the full "buildings_wsf" layer of outputs/best_available_footprints_cleaned.gpkg
(steps 1-3) and writes outputs/building_footprints.gpkg with a single
"buildings" layer: a curated, renamed set of columns, reprojected to WGS84.
Internal model inputs (embeddings, t-SNE, neighbour statistics, per-source
raster values, pipeline bookkeeping) are left out.
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from city_workspace import add_data_root_arg, enable_logging, load_city, resolve_data_root, skip_existing  # noqa: E402

# Screening thresholds come from the cleaning step itself, so the evidence
# columns always match the rules that kept each footprint.
_spec = importlib.util.spec_from_file_location(
    "drop_false_positives",
    Path(__file__).resolve().parents[1] / "2_data_cleaning" / "2_drop_false_positives.py",
)
screening = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(screening)

SOURCE_LAYER = "buildings_wsf"
OUTPUT_NAME = "building_footprints.gpkg"
OUTPUT_LAYER = "buildings"
OUTPUT_CRS = "EPSG:4326"

# Exported column -> source column, in output order.
COLUMNS = {
    # Identity and source
    "building_id": "integrated_id",
    "source": "geometry_dataset",
    "source_id": "geometry_source_id",
    "license": "geometry_license",
    "footprint_date": "footprint_date",
    "footprint_date_basis": "footprint_date_basis",
    "area_m2": "area_m2",
    "geometry_confidence": "geometry_confidence",
    # Height
    "height_m": "height_best_m",
    "height_source": "height_source",
    "height_confidence": "height_confidence",
    "review_required": "review_required",
    # Evidence that the footprint is a building (inputs to the cleaning rules)
    "google_building_presence": "google_building_presence",
    "dw_top_class": "dw_top_class_name",
    "dw_built_probability": "dw_built_probability",
    "embedding_outlier": None,  # derived below
    "corroborated_3dglobfp": "globfp_support",
    "building_evidence": None,  # derived below
    # Settlement age
    "wsf_year": "wsf_year",
    "wsf_method": "wsf_method",
    "segment_id": "segment_id",
}


def derive_evidence(data: gpd.GeoDataFrame) -> None:
    presence = pd.to_numeric(data["google_building_presence"], errors="coerce")
    dw_class = data["dw_top_class_name"].astype(str).str.lower()
    dw_probability = pd.to_numeric(data["dw_top_probability"], errors="coerce")
    date = pd.to_datetime(data["footprint_date"], errors="coerce", utc=True)
    score = pd.to_numeric(data["isolation_forest_score"], errors="coerce")

    data["embedding_outlier"] = (
        data["isolation_forest_outlier"].fillna(False).astype(bool)
        & (score >= screening.OUTLIER_SCORE_MARGIN)
    )
    signals = {
        "google_presence": presence >= screening.GOOGLE25D_HIGH_PRESENCE,
        "dw_built": (dw_class == "built") & (dw_probability >= screening.STRONG_BUILT_PROBABILITY),
        "3dglobfp": data["globfp_support"].fillna(False).astype(bool),
        "osm_recent": data["geometry_source"].eq("OpenStreetMap") & (date > screening.GOOGLE25D_DATE),
    }
    evidence = pd.Series("", index=data.index, dtype=object)
    for name, mask in signals.items():
        evidence = np.where(mask, np.where(evidence == "", name, evidence + "; " + name), evidence)
    data["building_evidence"] = evidence


def run(city, args) -> None:
    input_gpkg = city.outputs_dir / "best_available_footprints_cleaned.gpkg"
    output_gpkg = city.outputs_dir / OUTPUT_NAME
    if not input_gpkg.exists():
        raise FileNotFoundError(f"{input_gpkg} not found. Run the earlier step 3 stages first.")
    if skip_existing(output_gpkg, args.force, [input_gpkg]):
        return

    data = gpd.read_file(input_gpkg, layer=SOURCE_LAYER)
    print(f"Buildings loaded: {len(data):,}")
    derive_evidence(data)

    export = gpd.GeoDataFrame(
        {name: data[source or name].to_numpy() for name, source in COLUMNS.items()},
        geometry=data.geometry.to_numpy(), crs=data.crs,
    ).to_crs(OUTPUT_CRS)
    export["segment_id"] = pd.to_numeric(export["segment_id"], errors="coerce").astype("Int64")
    for column in ("review_required", "embedding_outlier", "corroborated_3dglobfp"):
        export[column] = export[column].astype(bool)

    output_gpkg.unlink(missing_ok=True)
    export.to_file(output_gpkg, layer=OUTPUT_LAYER, driver="GPKG")
    print(f"Columns: {len(COLUMNS)} (from {len(data.columns) - 1})")
    print("building_evidence:", export["building_evidence"].replace("", "(none)").value_counts().head(8).to_dict())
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
