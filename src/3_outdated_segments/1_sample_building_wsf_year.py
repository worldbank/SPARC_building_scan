#!/usr/bin/env python3
"""Sample the WSF-detected built-up epoch at each building, then compute a
per-segment baseline: the lower-quartile WSF epoch among that segment's own
buildings. This baseline is the per-segment T used by later stages to measure
how much of today's settled area postdates it.

The per-building samples (segment_id, wsf_epoch, wsf_year) are written as a
"buildings_wsf" layer in outputs/best_available_footprints_cleaned.gpkg,
next to the cleaned "buildings" layer.

Segments are a user-supplied external file -- e.g. a CIESIN City Segments
Layer v2 export with a native ID_SEG field, or any polygon layer. The internal
integer segment_id comes from a numeric ID column when there is one; otherwise
it is assigned, and a text ID column (e.g. an H3 index) is kept unchanged.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import rasterio
import shapely
from rasterio.features import rasterize
from rasterio.windows import Window
from rasterio.windows import transform as window_transform

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from city_workspace import add_data_root_arg, enable_logging, load_city, resolve_data_root, skip_existing  # noqa: E402


EPOCH1_YEAR = 2016.5  # epoch 1 = built-up by 2016-07-01; +0.5 year per epoch
SEGMENT_ID_CANDIDATES = ["ID_SEG", "segment_id"]
BUILDINGS_WSF_LAYER = "buildings_wsf"


def epoch_to_year(epoch) -> float:
    """Decimal year of a (possibly fractional) WSF epoch: 1 -> 2016.5,
    2 -> 2017.0, 14.25 -> 2023.125. NaN for missing or non-positive epochs."""
    if epoch is None or pd.isna(epoch) or epoch <= 0:
        return np.nan
    return EPOCH1_YEAR + (float(epoch) - 1) / 2


def _pixel_window(bounds, transform, shape, pad: float = 0.0) -> tuple[int, int, int, int]:
    """Row/col slice (r0, r1, c0, c1) covering bounds (+pad), clipped to the array."""
    minx, miny, maxx, maxy = bounds
    inv = ~transform
    cols, rows = zip(*(inv * (x, y) for x in (minx - pad, maxx + pad) for y in (miny - pad, maxy + pad)))
    r0, r1 = max(int(np.floor(min(rows))), 0), min(int(np.ceil(max(rows))) + 1, shape[0])
    c0, c1 = max(int(np.floor(min(cols))), 0), min(int(np.ceil(max(cols))) + 1, shape[1])
    return r0, r1, c0, c1


def _footprint_epochs(arr: np.ndarray, transform, geoms: np.ndarray) -> np.ndarray:
    """Majority non-zero epoch among the pixels each footprint touches (0 if none).

    Ties go to the earliest epoch (np.argmax returns the first maximum).
    """
    out = np.zeros(len(geoms), dtype="int16")
    for i, geom in enumerate(geoms):
        if geom is None or geom.is_empty:
            continue
        r0, r1, c0, c1 = _pixel_window(geom.bounds, transform, arr.shape)
        if r0 >= r1 or c0 >= c1:
            continue
        window = Window(c0, r0, c1 - c0, r1 - r0)
        sub = arr[r0:r1, c0:c1]
        mask = rasterize(
            [(geom, 1)], out_shape=sub.shape, transform=window_transform(window, transform),
            all_touched=True, fill=0, dtype="uint8",
        ).astype(bool)
        vals = sub[mask]
        vals = vals[vals > 0]
        if vals.size:
            out[i] = np.bincount(vals).argmax()
    return out


def _nearest_epochs(arr: np.ndarray, transform, geoms: gpd.GeoSeries, max_distance: float):
    """Epoch of the nearest built-up pixel within max_distance of each footprint.

    Distance is footprint-to-pixel-edge. Equidistant pixels resolve to the
    earliest epoch. Returns (epoch, distance) arrays; 0 / NaN where none found.
    """
    epochs = np.zeros(len(geoms), dtype="int16")
    dists = np.full(len(geoms), np.nan)
    if len(geoms) == 0 or max_distance <= 0:
        return epochs, dists

    # Only built pixels near the remaining footprints.
    r0, r1, c0, c1 = _pixel_window(geoms.total_bounds, transform, arr.shape, pad=max_distance)
    rows, cols = np.nonzero(arr[r0:r1, c0:c1] > 0)
    if rows.size == 0:
        return epochs, dists
    rows, cols = rows + r0, cols + c0
    xa, ya = transform * (cols, rows)
    xb, yb = transform * (cols + 1, rows + 1)
    pixels = gpd.GeoDataFrame(
        {"pix_epoch": arr[rows, cols].astype("int16")},
        geometry=shapely.box(np.minimum(xa, xb), np.minimum(ya, yb), np.maximum(xa, xb), np.maximum(ya, yb)),
        crs=geoms.crs,
    )
    left = gpd.GeoDataFrame({"pos": np.arange(len(geoms))}, geometry=geoms.to_numpy(), crs=geoms.crs)
    near = gpd.sjoin_nearest(left, pixels, how="inner", max_distance=max_distance, distance_col="dist")
    near = near.sort_values(["pos", "dist", "pix_epoch"]).drop_duplicates("pos")
    epochs[near["pos"].to_numpy()] = near["pix_epoch"].to_numpy()
    dists[near["pos"].to_numpy()] = near["dist"].to_numpy()
    return epochs, dists


def sample_wsf_epochs(geoms: gpd.GeoSeries, wsf_path: Path, max_distance: float):
    """Assign a WSF epoch to each building footprint.

    1. footprint: majority non-zero epoch among all pixels the footprint touches.
    2. nearest:   for the rest, the nearest built-up pixel within max_distance.
    3. none:      epoch 0 (no built-up detected nearby).
    """
    with rasterio.open(wsf_path) as src:
        if src.crs is not None and geoms.crs is not None and src.crs != geoms.crs:
            geoms = geoms.to_crs(src.crs)
        arr = src.read(1)
        transform = src.transform
        if src.nodata is not None:
            arr = np.where(arr == src.nodata, 0, arr)
    arr = np.clip(arr, 0, None).astype("int16")

    epochs = _footprint_epochs(arr, transform, geoms.to_numpy())
    method = np.where(epochs > 0, "footprint", "none").astype(object)
    dist = np.where(epochs > 0, 0.0, np.nan)

    missing = np.flatnonzero(epochs == 0)
    near_epochs, near_dist = _nearest_epochs(arr, transform, geoms.iloc[missing], max_distance)
    found = near_epochs > 0
    epochs[missing[found]] = near_epochs[found]
    method[missing[found]] = "nearest"
    dist[missing[found]] = near_dist[found]

    counts = pd.Series(method).value_counts()
    print(
        "WSF epoch assignment: "
        + ", ".join(f"{k}={counts.get(k, 0):,}" for k in ["footprint", "nearest", "none"])
        + f" (max_distance={max_distance:g} m)"
    )
    return epochs, method, dist


def load_segments(path: Path, layer: str | None, id_field: str | None, crs) -> tuple[gpd.GeoDataFrame, str]:
    segments = gpd.read_file(path, layer=layer) if layer else gpd.read_file(path)
    # GeoPackage reserves "fid" for its own feature-id column; an explicit data
    # column with that name (e.g. from a KML-derived merge) fails on write.
    fid_columns = [c for c in segments.columns if c.lower() == "fid"]
    if fid_columns:
        segments = segments.drop(columns=fid_columns)
    segments = segments.loc[segments.geometry.notna() & ~segments.geometry.is_empty].copy()
    invalid = ~shapely.is_valid(segments.geometry.to_numpy())
    if invalid.any():
        segments.loc[invalid, "geometry"] = shapely.make_valid(segments.loc[invalid, "geometry"].to_numpy())
    segments = segments.to_crs(crs).reset_index(drop=True)

    if id_field is None:
        id_field = next((c for c in SEGMENT_ID_CANDIDATES if c in segments.columns), None)
    if id_field is not None:
        if id_field not in segments.columns:
            raise KeyError(f"Segment ID field {id_field!r} not in {path}")
        numeric = pd.to_numeric(segments[id_field], errors="coerce")
        if numeric.notna().sum() < segments[id_field].notna().sum():
            # Text IDs (e.g. H3 indexes) are kept as an attribute; the integer
            # segment_id used for rasterizing is assigned below.
            print(f"Segment ID field {id_field!r} is not numeric; keeping it and assigning segment_id.")
            segments = segments.dissolve(by=id_field, aggfunc="first", dropna=False).reset_index()
            id_field = None
    if id_field is None:
        id_field = "segment_id"
        segments = segments.drop(columns=[id_field], errors="ignore")
        segments[id_field] = np.arange(1, len(segments) + 1)
        print(f"Assigned sequential {id_field}.")
        return segments, id_field
    print(f"Using segment ID field: {id_field}")
    segments[id_field] = pd.to_numeric(segments[id_field], errors="coerce").astype("Int64")

    # Features with no ID (e.g. outer coverage intentionally added to extend
    # to the full AOI) are kept, not dropped -- each gets a new, unique ID.
    missing_id = segments[id_field].isna()
    if missing_id.any():
        next_id = int(segments[id_field].max(skipna=True) or 0) + 1
        segments.loc[missing_id, id_field] = range(next_id, next_id + int(missing_id.sum()))
        print(f"Assigned new IDs to {missing_id.sum()} feature(s) with no {id_field} (e.g. outer AOI coverage).")

    # Features sharing the same ID (a segment split into pieces by an
    # upstream overlay/union) are dissolved back into one multi-part segment,
    # so each ID is represented by exactly one row.
    duplicated = segments[id_field].duplicated(keep=False)
    if duplicated.any():
        n_ids = segments.loc[duplicated, id_field].nunique()
        print(f"Dissolving {duplicated.sum()} feature(s) sharing an ID back into {n_ids} segment(s).")
        segments = segments.dissolve(by=id_field, aggfunc="first").reset_index()

    return segments, id_field


def run(city, args) -> None:
    output_dir = city.sources_dir / "segments"
    output_gpkg = output_dir / f"{city.slug}_segments_baseline.gpkg"
    buildings_path = city.outputs_dir / "best_available_footprints_cleaned.gpkg"
    wsf_path = city.sources_dir / "wsf" / f"{city.slug}_wsf.tif"
    if skip_existing(output_gpkg, args.force, [buildings_path, wsf_path, Path(args.segments)]):
        return
    output_dir.mkdir(parents=True, exist_ok=True)

    if not buildings_path.exists():
        raise FileNotFoundError(f"{buildings_path} not found. Run step 2 (2_data_cleaning) first.")
    buildings = gpd.read_file(buildings_path, layer="buildings")
    print(f"Buildings loaded: {len(buildings):,}")

    segments, id_field = load_segments(Path(args.segments), args.segments_layer, args.segments_id_field, buildings.crs)
    print(f"Segments loaded: {len(segments):,}")

    points = gpd.GeoDataFrame(
        {"row": np.arange(len(buildings))},
        geometry=shapely.point_on_surface(buildings.geometry.to_numpy()),
        crs=buildings.crs,
    )
    joined = gpd.sjoin(points, segments[[id_field, "geometry"]], how="left", predicate="within")
    joined = joined.sort_index().loc[~joined.index.duplicated(keep="first")]
    segment_id = joined.set_index("row")[id_field].reindex(range(len(buildings)))

    if not wsf_path.exists():
        raise FileNotFoundError(f"{wsf_path} not found. Run 0_download_wsf.py first.")
    samples, method, dist = sample_wsf_epochs(buildings.geometry, wsf_path, args.max_distance)

    buildings_wsf = pd.DataFrame({
        "segment_id": segment_id.to_numpy(),
        "wsf_epoch": samples,
        "wsf_method": method,
        "wsf_dist_m": dist,
    })
    buildings_wsf["wsf_year"] = buildings_wsf["wsf_epoch"].apply(epoch_to_year)

    assigned = buildings_wsf["segment_id"].notna().sum()
    print(f"Buildings assigned to a segment: {assigned:,} / {len(buildings):,}")

    detected = buildings_wsf[buildings_wsf["wsf_epoch"] > 0]
    stats = detected.groupby("segment_id")["wsf_epoch"].quantile(0.25).rename("baseline_epoch")
    counts = buildings_wsf.groupby("segment_id").size().rename("building_count")

    segments = segments.merge(stats, left_on=id_field, right_index=True, how="left")
    segments = segments.merge(counts, left_on=id_field, right_index=True, how="left")
    segments["building_count"] = segments["building_count"].fillna(0).astype("int64")
    segments["baseline_epoch"] = segments["baseline_epoch"].round(2)
    segments["baseline_year"] = segments["baseline_epoch"].apply(epoch_to_year)

    with_baseline = segments["baseline_epoch"].notna().sum()
    print(f"Segments with a usable baseline: {with_baseline:,} / {len(segments):,}")

    buildings["segment_id"] = buildings_wsf["segment_id"].to_numpy()
    buildings["wsf_epoch"] = buildings_wsf["wsf_epoch"].to_numpy()
    buildings["wsf_year"] = buildings_wsf["wsf_year"].to_numpy()
    buildings["wsf_method"] = buildings_wsf["wsf_method"].to_numpy()
    buildings["wsf_dist_m"] = buildings_wsf["wsf_dist_m"].to_numpy()
    buildings.to_file(buildings_path, layer=BUILDINGS_WSF_LAYER, driver="GPKG")
    print(f"Saved: {buildings_path} (layer: {BUILDINGS_WSF_LAYER})")

    # Written after the buildings layer, so this stage's output stays newer
    # than the (just modified) cleaned GeoPackage it reads.
    segments = segments.rename(columns={id_field: "segment_id"})
    segments.to_file(output_gpkg, layer="segments_baseline", driver="GPKG")
    print(f"Saved: {output_gpkg}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--city", required=True, help="Prepared city slug")
    parser.add_argument("--segments", required=True, help="Path to an external segments polygon file")
    parser.add_argument("--segments-layer", help="Layer name, if the segments file has multiple layers")
    parser.add_argument("--segments-id-field", help="Segment ID column (default: auto-detect, else assign)")
    parser.add_argument(
        "--max-distance", type=float, default=10.0,
        help="Max distance (m, in the buildings' CRS) to the nearest built-up WSF pixel for buildings "
             "whose own footprint pixels are all non-built (default: 10)",
    )
    parser.add_argument("--force", action="store_true")
    add_data_root_arg(parser)
    args = parser.parse_args()

    data_root = resolve_data_root(args.data_root)
    city = load_city(args.city, data_root)
    enable_logging(city.log_path)
    run(city, args)


if __name__ == "__main__":
    main()
