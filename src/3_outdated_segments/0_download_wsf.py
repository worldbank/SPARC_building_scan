#!/usr/bin/env python3
"""Stream and clip the WSF Tracker raster for one prepared city.

Source: World Settlement Footprint Tracker, streamed from the public GeoZarr
store on Source Cooperative (mindearth/wsf). Pixel value is a uint8 "earliest
built-up epoch" index: 0 = nodata / never detected as built-up; 1..N = the
biannual epoch (1 = built-up by 2016-07-01, 2 = first built-up by 2017-01-01,
... +6 months per step). N grows by one with each six-monthly release.

MindEarth keeps only the latest release and deletes older stores, so the store
is resolved at run time from MindEarth's STAC collection (falling back to
listing the bucket), and the release used is recorded next to the raster.

The clipped raster is reprojected to the city's analysis CRS so pixel counts
translate directly to m^2 in later stages.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import numpy as np
import requests

import geopandas as gpd
import obstore
import rasterio
import rasterio.mask
import rioxarray  # noqa: F401 -- registers the .rio accessor on xarray objects
import xarray as xr
from rasterio.warp import Resampling, calculate_default_transform, reproject
from zarr.storage import ObjectStore

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from city_workspace import add_data_root_arg, enable_logging, load_city, resolve_data_root, skip_existing  # noqa: E402


WSF_BUCKET = "us-west-2.opendata.source.coop"
WSF_ROOT_PREFIX = "mindearth/wsf"
WSF_STAC_COLLECTION = (
    "https://raw.githubusercontent.com/mindearth/opendata/main/collections/wsf/collection.json"
)
WSF_VARIABLE = "wsf_tracker"
S3_CONFIG = {"aws_skip_signature": "true", "aws_region": "us-west-2"}
STORE_NAME = re.compile(r"World_WSF_(\d{2})(\d{2})\.zarr")


def resolve_wsf_store() -> str:
    """Prefix (within WSF_BUCKET) of the current WSF Tracker release."""
    try:
        response = requests.get(WSF_STAC_COLLECTION, timeout=60)
        response.raise_for_status()
        href = response.json()["assets"]["zarr"]["alternate"]["s3"]["href"]
        prefix = href.removeprefix(f"s3://{WSF_BUCKET}/").rstrip("/")
        print(f"WSF release from STAC: {prefix}")
        return prefix
    except Exception as exc:  # network/schema problem -> list the bucket instead
        print(f"WARNING: WSF STAC lookup failed ({exc}); listing the bucket instead.")
    store = obstore.store.S3Store(bucket=WSF_BUCKET, prefix=WSF_ROOT_PREFIX, config=S3_CONFIG)
    names = [
        p.rstrip("/").split("/")[-1]
        for p in obstore.list_with_delimiter(store)["common_prefixes"]
    ]
    releases = sorted(n for n in names if STORE_NAME.fullmatch(n))
    if not releases:
        raise RuntimeError(f"No WSF Tracker store found under s3://{WSF_BUCKET}/{WSF_ROOT_PREFIX}")
    return f"{WSF_ROOT_PREFIX}/{releases[-1]}"


def last_epoch(prefix: str) -> int | None:
    """N = 2 x (YY - 16) + (1 if MM == 07): the highest epoch in the release."""
    match = STORE_NAME.search(prefix)
    if not match:
        return None
    year, month = int(match.group(1)), int(match.group(2))
    return 2 * (year - 16) + (1 if month == 7 else 0)


def stream_clip_wsf(prefix: str, boundary_wgs84, bbox_wgs84: tuple[float, float, float, float]):
    """Stream the WSF Tracker raster, clipped to boundary_wgs84 (EPSG:4326)."""
    store = obstore.store.S3Store(bucket=WSF_BUCKET, prefix=prefix, config=S3_CONFIG)
    zarr_store = ObjectStore(store, read_only=True)
    ds = xr.open_zarr(zarr_store, group="0", decode_coords="all", mask_and_scale=False)

    west, south, east, north = bbox_wgs84
    subset = ds[WSF_VARIABLE].sel(x=slice(west, east), y=slice(north, south))  # y descending
    with subset.rio.to_rasterio_dataset() as subset_rio:
        out_image, out_transform = rasterio.mask.mask(
            subset_rio, [boundary_wgs84.buffer(0)], crop=True, nodata=0
        )
        out_meta = subset_rio.meta.copy()
        out_meta.update({
            "driver": "GTiff",
            "height": out_image.shape[1],
            "width": out_image.shape[2],
            "transform": out_transform,
            "nodata": 0,
        })
    return out_image, out_meta


def reproject_to_crs(image, meta: dict, dst_crs: str):
    dst_transform, width, height = calculate_default_transform(
        meta["crs"], dst_crs, meta["width"], meta["height"], *rasterio.transform.array_bounds(
            meta["height"], meta["width"], meta["transform"]
        )
    )
    dst_meta = meta.copy()
    dst_meta.update({"crs": dst_crs, "transform": dst_transform, "width": width, "height": height})
    dst_image = np.zeros((meta["count"], height, width), dtype=image.dtype)
    reproject(
        source=image,
        destination=dst_image,
        src_transform=meta["transform"],
        src_crs=meta["crs"],
        dst_transform=dst_transform,
        dst_crs=dst_crs,
        resampling=Resampling.nearest,  # categorical epoch index -- never interpolate
    )
    return dst_image, dst_meta


def run(city, args) -> None:
    output_tif = city.sources_dir / "wsf" / f"{city.slug}_wsf.tif"
    if skip_existing(output_tif, args.force, [city.inputs_dir / "aoi.parquet"]):
        return
    output_tif.parent.mkdir(parents=True, exist_ok=True)

    aoi = gpd.read_parquet(city.inputs_dir / "aoi.parquet")
    aoi_wgs84 = aoi.to_crs(4326)
    boundary_wgs84 = aoi_wgs84.geometry.union_all()
    bbox_wgs84 = tuple(aoi_wgs84.total_bounds)

    prefix = resolve_wsf_store()
    print(f"Streaming WSF Tracker for bbox {bbox_wgs84}...")
    image, meta = stream_clip_wsf(prefix, boundary_wgs84, bbox_wgs84)
    print(f"Clipped raster: {image.shape}, CRS {meta['crs']}")

    analysis_crs = city.metadata["analysis_crs"]
    image, meta = reproject_to_crs(image, meta, analysis_crs)
    print(f"Reprojected to {analysis_crs}: {image.shape}")

    with rasterio.open(output_tif, "w", **meta) as dest:
        dest.write(image)
    release = {
        "store": f"s3://{WSF_BUCKET}/{prefix}",
        "release": prefix.rsplit("/", 1)[-1],
        "last_epoch": last_epoch(prefix),
        "max_epoch_in_aoi": int(np.max(image)) if image.size else None,
    }
    output_tif.with_suffix(".json").write_text(json.dumps(release, indent=2) + "\n")
    print(f"Saved: {output_tif} ({release['release']}, epochs 1-{release['last_epoch']})")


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
