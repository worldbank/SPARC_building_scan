#!/usr/bin/env python3
"""Attach Google 2.5D, TEMPO, and GBA.Height values to integrated footprints."""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import rasterio
import shapely
from affine import Affine
from pyproj import Transformer
from rasterio.enums import Resampling
from rasterio.features import geometry_mask
from rasterio.windows import Window, from_bounds

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from city_workspace import add_data_root_arg, enable_logging, load_city, resolve_data_root, skip_existing, write_gpkg  # noqa: E402
from build_integrated_footprints import (  # noqa: E402
    VALID_MAX_HEIGHT_M, VALID_MIN_HEIGHT_M, VECTOR_HEIGHT_SOURCES, compute_best_height,
    review_flag, valid_height,
)


RASTER_HEIGHT_SOURCES = [
    ("Google_2.5D_2023", "height_google_2_5d_m", "low"),
    ("GBA.Height", "height_gba_m", "low"),
    ("TEMPO_2023Q4", "height_tempo_m", "low"),
]
GOOGLE_PRESENCE_BAND = 3
PRESENCE_CHUNK_M = 500.0  # buildings are processed in ~500 m blocks, one raster read per block
GDAL_ENV = dict(
    GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
    CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif,.TIF",
    GDAL_HTTP_MULTIPLEX="YES",
    GDAL_HTTP_MERGE_CONSECUTIVE_RANGES="YES",
    GDAL_CACHEMAX=512,
)


def cloud_url(uri: str) -> str:
    if uri.startswith("gs://"):
        bucket, key = uri[5:].split("/", 1)
        return f"https://storage.googleapis.com/{bucket}/{key}"
    return uri


def google_cogs(records: list[dict], aoi_bounds: tuple[float, ...]) -> list[str]:
    xmin, ymin, xmax, ymax = aoi_bounds
    urls = []
    for record in records:
        path_value = record.get("manifest_path")
        if not path_value or not Path(path_value).exists():
            continue
        manifest = json.loads(Path(path_value).read_text())
        for tileset in manifest.get("tilesets", []):
            for source in tileset.get("sources", []):
                transform = source["affineTransform"]
                dimensions = source["dimensions"]
                left = float(transform["translateX"])
                top = float(transform["translateY"])
                right = left + float(transform["scaleX"]) * int(dimensions["width"])
                bottom = top + float(transform["scaleY"]) * int(dimensions["height"])
                tx0, tx1 = sorted((left, right))
                ty0, ty1 = sorted((bottom, top))
                if tx1 <= xmin or tx0 >= xmax or ty1 <= ymin or ty0 >= ymax:
                    continue
                prefix = manifest.get("uriPrefix", "")
                for uri in source.get("uris", []):
                    urls.append(cloud_url(prefix + uri))
    return sorted(set(urls))


def point_coordinates(data: gpd.GeoDataFrame) -> tuple[np.ndarray, np.ndarray]:
    points = shapely.point_on_surface(data.geometry.to_numpy())
    return shapely.get_x(points), shapely.get_y(points)


def sample_sources(
    paths: list[str], data: gpd.GeoDataFrame, bands: tuple[int, ...], downsample: int = 1
) -> tuple[list[np.ndarray], np.ndarray]:
    """Average valid samples when multiple source rasters cover a footprint point."""
    source_x, source_y = point_coordinates(data)
    totals = [np.zeros(len(data), dtype="float64") for _ in bands]
    counts = np.zeros(len(data), dtype="uint16")
    with rasterio.Env(**GDAL_ENV):
        for path in paths:
            with rasterio.open(path) as src:
                transformer = Transformer.from_crs(data.crs, src.crs, always_xy=True)
                x, y = transformer.transform(source_x, source_y)
                inside = (
                    (x >= src.bounds.left) & (x <= src.bounds.right)
                    & (y >= src.bounds.bottom) & (y <= src.bounds.top)
                )
                indexes = np.flatnonzero(inside)
                if not len(indexes):
                    continue
                if downsample > 1:
                    raw = from_bounds(
                        float(x[indexes].min()), float(y[indexes].min()),
                        float(x[indexes].max()), float(y[indexes].max()), src.transform,
                    )
                    col0 = max(0, math.floor(raw.col_off) - 1)
                    row0 = max(0, math.floor(raw.row_off) - 1)
                    col1 = min(src.width, math.ceil(raw.col_off + raw.width) + 2)
                    row1 = min(src.height, math.ceil(raw.row_off + raw.height) + 2)
                    window = Window(col0, row0, max(1, col1 - col0), max(1, row1 - row0))
                    out_width = max(1, math.ceil(window.width / downsample))
                    out_height = max(1, math.ceil(window.height / downsample))
                    raster = src.read(
                        bands, window=window,
                        out_shape=(len(bands), out_height, out_width),
                        masked=True, resampling=Resampling.bilinear,
                    )
                    reduced_transform = src.window_transform(window) * Affine.scale(
                        window.width / out_width, window.height / out_height
                    )
                    inverse = ~reduced_transform
                    columns, rows = inverse * (x[indexes], y[indexes])
                    rows = np.clip(np.floor(rows).astype(int), 0, out_height - 1)
                    columns = np.clip(np.floor(columns).astype(int), 0, out_width - 1)
                    sampled = np.ma.asarray(raster[:, rows, columns].T)
                else:
                    coordinates = zip(x[indexes], y[indexes])
                    sampled = np.ma.asarray(
                        list(src.sample(coordinates, indexes=bands, masked=True))
                    )
                if sampled.ndim == 1:
                    sampled = sampled[:, None]
                values = np.asarray(sampled.filled(np.nan), dtype="float64")
                valid = ~np.ma.getmaskarray(sampled).any(axis=1) & np.isfinite(values).all(axis=1)
                good_indexes = indexes[valid]
                if not len(good_indexes):
                    continue
                for number in range(len(bands)):
                    totals[number][good_indexes] += values[valid, number]
                counts[good_indexes] += 1
    outputs = [np.full(len(data), np.nan, dtype="float64") for _ in bands]
    valid = counts > 0
    for output, total in zip(outputs, totals):
        output[valid] = total[valid] / counts[valid]
    return outputs, counts


def polygon_max(paths: list[str], data: gpd.GeoDataFrame, band: int) -> np.ndarray:
    """Maximum of `band` over each footprint, at the raster's native resolution.

    A pixel counts when its centre falls inside the footprint (the same rule as
    Earth Engine's reduceRegions); a footprint containing no pixel centre falls
    back to every pixel it touches. Where several rasters cover a footprint the
    overall maximum is kept. NaN where no raster covers the footprint.
    """
    result = np.full(len(data), np.nan)
    with rasterio.Env(**GDAL_ENV):
        for path in paths:
            with rasterio.open(path) as src:
                geoms = data.geometry.to_crs(src.crs).to_numpy()
                bounds = shapely.bounds(geoms)
                b = src.bounds
                inside = np.flatnonzero(
                    (bounds[:, 2] > b.left) & (bounds[:, 0] < b.right)
                    & (bounds[:, 3] > b.bottom) & (bounds[:, 1] < b.top)
                )
                if not len(inside):
                    continue
                keys = pd.DataFrame({
                    "i": inside,
                    "cx": np.floor(bounds[inside, 0] / PRESENCE_CHUNK_M),
                    "cy": np.floor(bounds[inside, 1] / PRESENCE_CHUNK_M),
                })
                for _, group in keys.groupby(["cx", "cy"]):
                    idx = group.i.to_numpy()
                    gb = bounds[idx]
                    raw = from_bounds(
                        max(gb[:, 0].min(), b.left), max(gb[:, 1].min(), b.bottom),
                        min(gb[:, 2].max(), b.right), min(gb[:, 3].max(), b.top),
                        src.transform,
                    )
                    col0, row0 = max(0, math.floor(raw.col_off)), max(0, math.floor(raw.row_off))
                    col1 = min(src.width, math.ceil(raw.col_off + raw.width))
                    row1 = min(src.height, math.ceil(raw.row_off + raw.height))
                    if col1 <= col0 or row1 <= row0:
                        continue
                    window = Window(col0, row0, col1 - col0, row1 - row0)
                    array = src.read(band, window=window, masked=True)
                    if array.size == 0 or np.ma.getmaskarray(array).all():
                        continue
                    values = array.filled(np.nan).astype("float64")
                    transform = src.window_transform(window)
                    inverse = ~transform
                    for i, (x0, y0, x1, y1) in zip(idx, gb):
                        cols, rows = inverse * (np.array([x0, x1]), np.array([y1, y0]))
                        r0, r1 = max(int(np.floor(rows.min())), 0), min(int(np.ceil(rows.max())), values.shape[0])
                        c0, c1 = max(int(np.floor(cols.min())), 0), min(int(np.ceil(cols.max())), values.shape[1])
                        if r0 >= r1 or c0 >= c1:
                            continue
                        sub = values[r0:r1, c0:c1]
                        sub_transform = transform * Affine.translation(c0, r0)
                        for all_touched in (False, True):
                            hit = ~geometry_mask([geoms[i]], sub.shape, sub_transform, all_touched=all_touched)
                            picked = sub[hit]
                            picked = picked[np.isfinite(picked)]
                            if picked.size:
                                result[i] = np.fmax(result[i], picked.max())
                                break
    return result


def recompute_height_attributes(data: gpd.GeoDataFrame) -> None:
    compute_best_height(data, VECTOR_HEIGHT_SOURCES + RASTER_HEIGHT_SOURCES)
    review_flag(data)


def enrich(
    city: str, data_root: Path, google_presence: float, tempo_density: float, force: bool = False
) -> Path:
    paths = load_city(city, data_root)
    enable_logging(paths.log_path)
    output = paths.outputs_dir
    parquet_path = output / "best_available_footprints.parquet"
    manifest_path = paths.sources_dir / "height_sources.json"
    metadata_path = output / "height_enrichment_metadata.json"
    if not parquet_path.exists():
        raise FileNotFoundError(f"Build integrated footprints first: {parquet_path}")
    if not manifest_path.exists():
        raise FileNotFoundError(f"Acquire raster height sources first: {manifest_path}")
    # Fresh = written after the latest footprint build and source acquisition,
    # with the same thresholds.
    previous = json.loads(metadata_path.read_text()) if metadata_path.exists() else {}
    same_thresholds = (
        previous.get("google_2_5d", {}).get("presence_threshold") == google_presence
        and previous.get("tempo", {}).get("density_threshold") == tempo_density
    )
    if same_thresholds and skip_existing(
        metadata_path, force, [output / "footprint_lineage.parquet", manifest_path]
    ):
        return parquet_path
    data = gpd.read_parquet(parquet_path)
    manifest = json.loads(manifest_path.read_text())

    if "height_best_vector_m" not in data:
        data["height_best_vector_m"] = data.height_best_m
        data["height_source_vector"] = data.height_source

    google_urls = google_cogs(manifest.get("google_2_5d", []), tuple(data.total_bounds))
    if google_urls:
        # Height: value at the footprint's interior point, read at the 4 m
        # effective scale. Presence: maximum over the whole footprint at the
        # native 0.5 m grid -- the single presence definition used downstream
        # (height gating here, false-positive Rule B in step 2).
        (google_height,), google_samples = sample_sources(google_urls, data, (2,), downsample=8)
        google_presence_values = polygon_max(google_urls, data, GOOGLE_PRESENCE_BAND)
        google_valid = valid_height(google_height) & (google_presence_values >= google_presence)
        google_height[~google_valid] = np.nan
    else:
        google_height = np.full(len(data), np.nan)
        google_presence_values = np.full(len(data), np.nan)
        google_samples = np.zeros(len(data), dtype="uint16")

    tempo_records = manifest.get("tempo", [])
    tempo_paths = [record.get("local_path") or record.get("cog_url") for record in tempo_records]
    tempo_paths = [value for value in tempo_paths if value]
    if tempo_paths:
        (tempo_density_values, tempo_height_normalized), tempo_samples = sample_sources(
            tempo_paths, data, (1, 2)
        )
        tempo_height = tempo_height_normalized * 100.0
        tempo_valid = valid_height(tempo_height) & (tempo_density_values >= tempo_density)
        tempo_height[~tempo_valid] = np.nan
    else:
        tempo_density_values = np.full(len(data), np.nan)
        tempo_height = np.full(len(data), np.nan)
        tempo_samples = np.zeros(len(data), dtype="uint16")

    gba_paths = [record.get("local_path") for record in manifest.get("gba_height", [])]
    gba_paths = [value for value in gba_paths if value and Path(value).exists()]
    if gba_paths:
        (gba_height,), gba_samples = sample_sources(gba_paths, data, (1,))
        gba_height[~valid_height(gba_height)] = np.nan
    else:
        gba_height = np.full(len(data), np.nan)
        gba_samples = np.zeros(len(data), dtype="uint16")

    data["height_google_2_5d_m"] = google_height
    data["google_building_presence"] = google_presence_values
    data["height_google_sample_count"] = google_samples.astype("int16")
    data["height_tempo_m"] = tempo_height
    data["tempo_building_density"] = tempo_density_values
    data["height_tempo_sample_count"] = tempo_samples.astype("int16")
    data["height_gba_m"] = gba_height
    data["height_gba_sample_count"] = gba_samples.astype("int16")
    recompute_height_attributes(data)

    data.to_parquet(parquet_path, index=False)
    write_gpkg(data, output / "best_available_footprints.gpkg", "buildings")

    summary_path = output / "summary.json"
    summary = json.loads(summary_path.read_text()) if summary_path.exists() else {}
    summary.update({
        "height_available": int(data.height_best_m.notna().sum()),
        "review_required": int(data.review_required.sum()),
        "height_raster_enrichment": {
            "assignment": "heights at footprint point-on-surface; Google presence = max over footprint at 0.5 m",
            "google_2_5d_2023_buildings": int(np.isfinite(google_height).sum()),
            "tempo_2023q4_buildings": int(np.isfinite(tempo_height).sum()),
            "gba_height_buildings": int(np.isfinite(gba_height).sum()),
            "google_presence_threshold": google_presence,
            "tempo_density_threshold": tempo_density,
        },
    })
    summary_path.write_text(json.dumps(summary, indent=2) + "\n")
    metadata = {
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "assignment_method": (
            "Heights: point-on-surface sampling (Google read at its 4 m effective "
            "scale; overlapping raster samples averaged). Google building presence: "
            "maximum over the footprint at the native 0.5 m grid (pixel centres inside "
            "the footprint, all touched pixels if none), maximum across overlapping tiles"
        ),
        "valid_height_range_m": [VALID_MIN_HEIGHT_M, VALID_MAX_HEIGHT_M],
        "google_2_5d": {
            "vintage": "2023-06-30", "height_band": 2, "presence_band": GOOGLE_PRESENCE_BAND,
            "presence_statistic": "max over footprint, native 0.5 m",
            "presence_threshold": google_presence, "cogs_opened": len(google_urls),
        },
        "tempo": {
            "vintage": "2023 Q4", "density_band": 1, "height_band": 2,
            "height_scale_m": 100, "density_threshold": tempo_density,
            "cogs_opened": len(tempo_paths),
        },
        "gba_height": {"height_band": 1, "local_tiles": len(gba_paths)},
        "best_height_priority": [
            name for name, _, _ in VECTOR_HEIGHT_SOURCES + RASTER_HEIGHT_SOURCES
        ],
        "interpretation": (
            "Raster heights describe the cell containing the footprint interior point; "
            "they are not independent per-building measurements."
        ),
    }
    metadata_path.write_text(
        json.dumps(metadata, indent=2) + "\n"
    )
    print(json.dumps(summary.get("height_raster_enrichment", {}), indent=2))
    return parquet_path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--city", required=True, help="Prepared city slug")
    parser.add_argument(
        "--google-presence-threshold", type=float, default=0.5,
        help="Minimum Google building-presence value required for its height",
    )
    parser.add_argument(
        "--tempo-density-threshold", type=float, default=0.001,
        help="Minimum TEMPO building-density value required for its height",
    )
    parser.add_argument("--force", action="store_true")
    add_data_root_arg(parser)
    args = parser.parse_args()
    if not 0 <= args.google_presence_threshold <= 1:
        raise ValueError("Google presence threshold must be between 0 and 1")
    if not 0 <= args.tempo_density_threshold <= 1:
        raise ValueError("TEMPO density threshold must be between 0 and 1")
    data_root = resolve_data_root(args.data_root)
    path = enrich(
        args.city, data_root, args.google_presence_threshold, args.tempo_density_threshold,
        args.force,
    )
    print(f"Updated: {path}")


if __name__ == "__main__":
    main()
