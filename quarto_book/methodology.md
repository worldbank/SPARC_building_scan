---
title: "Methodology"
subtitle: "Open-Source Layers"
---

This page documents the workflow for option 1.

## Data Sources

The Building Scan workflow leverages various open-source geospatial layers to generate building footprints and heights.

### Footprint sources

#### Overture Maps Buildings

Overture Maps Buildings is a global vector building layer published by the Overture Maps Foundation. Overture conflates several major open and openly licensed footprint sources — OpenStreetMap (OSM), Google Open Buildings, Microsoft Global ML Building Footprints, Esri, and Meta — into a single layer of roughly 2.3 billion footprints, prioritizing community-contributed OSM geometry over machine-learning-derived sources during conflation.

[[Overture Maps Foundation](https://docs.overturemaps.org/). (2024).]{.small .text-muted}

#### 3D-GloBFP

3D-GloBFP is the first global building-footprint dataset to include a modeled height for every individual building. Its footprint geometries are drawn primarily from Microsoft's Global ML Building Footprints (~1.3 billion structures, ca. 2020) and augmented in East Asia with ~280 million building footprints of Shi et al. (2024), produced with their Comprehensive Large-Scale Mapping (CLSM) framework, to address known coverage gaps in the region.

[Che, Y., Li, X., Liu, X., Wang, Y., Liao, W., Zheng, X., et al. [(2024)](https://doi.org/10.5194/essd-16-5357-2024). 3D-GloBFP: The first global three-dimensional building footprint dataset. *Earth System Science Data*, 16, 5357–5374.]{.small .text-muted}

### Raster height sources

We sample three gridded height products to fill heights where no vector height is available. They describe the raster cell containing a building, not the building itself, so they are treated as low-confidence estimates.

| Source | Vintage | Bands used | Access |
|---|---|---|---|
| Google Open Buildings 2.5D Temporal | 2023-06-30 | Band 2 height (m), band 3 building presence (0.5 m grid, 4 m effective resolution) | Cloud-optimized GeoTIFFs (COGs), streamed |
| GBA.Height (Global Building Atlas) | — | Band 1 height (m), 3 m resolution | GeoTIFF tiles extracted from the official mediaTUM ZIP archives |
| TEMPO | 2023 Q4 | Band 1 building density, band 2 normalized height (× 100 m) | COGs, streamed by default or optionally downloaded |

The full workflow has four distinct steps: data integration, data cleaning, flagging urban areas for review, and height attribution. Preliminary heights are attached during data integration and refined in the height attribution step.

Every stage reuses its existing output unless that output is older than one of its inputs (for example, after an upstream stage was rerun) or `--force` is given, so rerunning a step after changing an earlier one rebuilds what is out of date.

## 1) Data Integration

The integration step (`src/1_data_integration`) combines Overture Maps Buildings and 3D-GloBFP into a single "best-available" footprint layer for a city, with one geometry per building, a best-available height, and attributes describing each footprint's source, confidence, and need for review. `run_workflow.py` runs the scripts below in order.

| Stage | Script | Purpose |
|---|---|---|
| 1 | `prepare_city.py` | Set up the city workspace |
| 2 | `download_overture.py`, `download_3d_globfp.py` | Download footprint sources for the AOI |
| 3 | `build_integrated_footprints.py` | Clean, merge, deduplicate, and attribute footprints |
| 4 | `acquire_height_sources.py`, `enrich_raster_heights.py` | Attach raster heights and finalize the best height |

### 1.1. Prepare inputs

The user supplies a city name and an area of interest (AOI) polygon. The AOI is reprojected to a local UTM zone, which is used for all area and overlap calculations. Reporting segments are not part of this step; they are supplied in step 3.

### 1.2. Download footprint sources

- **Overture:** buildings within the AOI's bounding box are downloaded as GeoParquet using the `overturemaps` CLI. The latest release is used unless one is given with `--overture-release`; the release actually used is recorded in `summary.json`. Pinning the release makes reruns reproducible, since Overture's content and metadata change between releases.
- **3D-GloBFP:** the tile catalog is read from Figshare, every tile intersecting the AOI bounding box is downloaded, verified against its MD5 checksum, and extracted.

### 1.3. Clean and harmonize

Each source is cleaned independently:

1. Reproject to the analysis CRS.
2. Drop null or empty geometries, repair invalid ones, and keep only polygons.
3. Drop footprints smaller than **4 m²**.
4. Keep footprints whose interior point (point-on-surface) falls inside the AOI. Footprints are never clipped, so buildings straddling the AOI boundary stay whole.

#### Resolve overlapping footprints

We pool the two sources and resolve conflicting footprints so each building is represented once.

- **Conflict rule:** two footprints conflict when their intersection is at least **0.01 m²** *and* covers at least **5%** of the smaller footprint. Smaller overlaps are treated as boundary slivers, and both footprints are kept.
- **Ranking:** candidates are ranked by source priority (OpenStreetMap > Overture non-OSM > 3D-GloBFP), then by footprint date (most recent first), then by ID.
  - *Why source before date:* footprint dates are not comparable across sources. The 3D-GloBFP date is the dataset's 2020 vintage, not when each building was observed, and Overture's `update_time` records when a record was last edited or ingested, not when the building was captured. Within a source, dates are more consistent and break ties. OSM ranks above other Overture sources because human-digitized geometry is generally more accurate than machine-learning-derived footprints.
  - *Trade-off:* an outdated footprint from a higher-priority source (e.g., a demolished building still in OSM) is kept over a newer, lower-priority one. We leave such cases for later cleaning and review steps.
- **Selection:** footprints are visited in rank order. A footprint is kept unless it conflicts with one already kept, in which case it is suppressed.

In practice, Overture geometry is kept wherever it exists, and 3D-GloBFP adds buildings that Overture is missing. Every suppressed footprint is recorded in a lineage table alongside the footprint that replaced it.

### 1.4. Attribute the integrated footprints

**3D-GloBFP support.** A footprint is *supported* when a 3D-GloBFP footprint overlaps it by at least 1 m² and 35% of the smaller footprint. This is an independent check that the building exists and does not affect which geometry is selected. A footprint taken from 3D-GloBFP is never counted as supporting itself.

**Preliminary height.** Each footprint takes the first valid value (0.5–100 m.) from the following, in priority order:

1. Native Overture height
2. OSM floor count × 3 m (for 1–40 floors)
3. 3D-GloBFP modeled height, taken from the 3D-GloBFP footprint containing the building's interior point (or from the footprint itself, if it came from 3D-GloBFP)

**Geometry confidence.**

| Confidence | Criteria |
|---|---|
| High | OSM footprint that is supported by 3D-GloBFP or has been edited more than once in OSM |
| Medium | Any other OSM footprint; non-OSM Overture footprint supported by 3D-GloBFP; 3D-GloBFP footprint with a height |
| Low | All other footprints |

#### Raster height enrichment

The raster height sources are located for the AOI. Heights are sampled at each footprint's interior point (Google at its 4 m effective resolution); where several rasters cover a point, valid values are averaged. Raster heights are only accepted when they fall within 0.5–100 m. Additionally, Google building presence must be ≥ 0.5, and TEMPO building density must be ≥ 0.001.

**Google building presence** (`google_building_presence`) is the **maximum presence over the whole footprint**, read at the native 0.5 m grid: every pixel whose centre falls inside the footprint is considered (every pixel the footprint touches, if it contains no pixel centre), and the maximum is taken across overlapping tiles. This single value is used both to accept Google heights here and to screen false positives in step 2.

The best height is then recomputed across all six sources, in order of priority:

| Priority | Source | Height confidence |
|---|---|---|
| 1 | Native Overture height | High |
| 2 | OSM floors × 3 m | Medium |
| 3 | 3D-GloBFP | Medium |
| 4 | Google 2.5D (2023) | Low |
| 5 | GBA.Height | Low |
| 6 | TEMPO (2023 Q4) | Low |

**Review flag.** A footprint is flagged for review (`review_required`) when its geometry confidence is low, or when two or more height sources disagree by more than 5 m.

### Outputs

Outputs are written to `<data-root>/<city>/outputs/`:

- `best_available_footprints.parquet` / `.gpkg`: the integrated footprints with source, height, confidence, and review attributes
- `footprint_lineage.parquet` / `.csv`: each selected footprint and the footprints it replaced
- `summary.json`: input and output counts, source breakdown, Overture release, and parameters used
- `height_enrichment_metadata.json`: raster sources, bands, thresholds, and height priority order
- `overview.png`: maps of the selected geometry source and best vector height

## 2) Data Cleaning

The cleaning step (`src/2_data_cleaning`) removes likely false positives from the integrated footprints using satellite-derived evidence of whether a building is present. It then adds neighborhood statistics for later review. `run_workflow.py` runs the scripts below in order.

| Stage | Script | Purpose |
|---|---|---|
| 0 | `0_get_gee_data.py` | Attach Earth Engine land-cover, embedding, and building-presence values to each footprint |
| 1 | `1_detect_outliers.py` | Flag embedding outliers with an Isolation Forest |
| 2 | `2_drop_false_positives.py` | Drop footprints with evidence of being false positives |
| 3 | `3_finalize_buildings.py` | Compute neighbor statistics |

### 2.1. Attach remote-sensing evidence

We start from all integrated footprints (≥ 4 m², from step 1) and use Google Earth Engine to summarize two raster datasets over each footprint:

| Dataset | Year | Resolution | Footprint value |
|---|---|---|---|
| AlphaEarth satellite embeddings | 2025 | 10 m | Mean of each of the 64 embedding bands |
| Dynamic World land cover | 2025 | 10 m | Class with the highest mean probability (annual mean, then footprint mean) and that probability |

Google Open Buildings 2.5D building presence is not recomputed here: the cleaning rules use `google_building_presence` from step 1 (maximum over the footprint at 0.5 m).

### 2.2. Detect embedding outliers

Footprints whose embeddings differ markedly from the rest of the city are likely to be something other than a building (e.g., vegetation, bare ground, or water). We standardize the 64 embedding bands and fit an Isolation Forest (**300** estimators, contamination rate of **0.05**), which labels the most anomalous 5% of footprints in each city as candidate outliers. Footprints are fitted in a fixed order (by source feature ID), so the same data always gives the same outliers. These candidates are then narrowed by the conditions in 2.3.

### 2.3. Drop false positives

Both conditions and the date safeguard use a single reference date: **2023-06-30**, the date of the Google 2.5D image. A footprint mapped after it cannot be expected to appear in that image.

A footprint is removed when either of two conditions holds:

- **Embedding evidence:** the footprint is a clear embedding outlier (Isolation Forest score ≥ **0.025**; footprints just past the 5% cut change between runs, so they are not used), its top Dynamic World class is not built (or is built with a probability below **0.3**), its Google 2.5D building presence is below **0.5** (or unavailable), and its geometry confidence is not high.
- **Presence evidence:** its Google 2.5D building presence (maximum over the footprint) is **≤ 0.1**, and its footprint date is on or before **2023-06-30** or it has no date. Undated footprints are the machine-learning footprints Overture takes from Google and Microsoft. Footprints with no Google 2.5D coverage are not tested.

Two safeguards override both conditions. A footprint is always kept if:

- it is an OpenStreetMap footprint dated after **2023-06-30**, or
- its top Dynamic World class is built with a probability of at least **0.3**. Dynamic World is a 10 m annual mean, so small buildings rarely reach high "built" probabilities.

Only OSM dates are trusted for the safeguard: for other Overture sources, `update_time` records when a record was ingested, not when the building was captured, and it varies between Overture releases.

### 2.4. Compute neighbor statistics

For each footprint, we find all other footprints within **50 m** (edge-to-edge) and record their number, the mean, minimum, and maximum of their areas, and the mean, minimum, and maximum of their distances. These support the next step: reviewing urban areas.

### Outputs

The cleaned footprints are written to `<data-root>/<city>/outputs/best_available_footprints_cleaned.gpkg`, with all step 1 attributes plus the Earth Engine values, outlier scores, and neighbor statistics. Intermediate results are kept in `<data-root>/<city>/sources/`:

- `gee/`: footprints with Earth Engine values (`.gpkg` and `.csv`)
- `gee/outlier_results/`: footprints with Isolation Forest results and t-SNE diagnostic plots
- `cleaning/`: footprints remaining after false positives are dropped

## 3) Flag Areas for Review

The review step (`src/3_outdated_segments`) identifies urban areas (grouped blocks) where the building footprint layer is likely out of date — where satellite evidence shows meaningfully more settled area today than the footprints we currently have account for. `run_workflow.py` runs the scripts below in order.

| Stage | Script | Purpose |
|---|---|---|
| 0 | `0_download_wsf.py` | Stream and clip the WSF Tracker raster for the AOI |
| 1 | `1_sample_building_wsf_year.py` | Establish each segment's baseline from its own buildings |
| 2 | `2_compute_settled_change.py` | Measure settled-area growth since each segment's baseline |
| 3 | `3_flag_outdated_segments.py` | Flag segments whose footprints are likely outdated |

### 3.1. Stream the WSF Tracker raster

We use the World Settlement Footprint (WSF) Tracker, a global biannual record of built-up land cover since 2016 at 10 m resolution. Each pixel's value is the earliest epoch at which it was detected as built-up: **0** means never detected; **1** means built-up by 2016-07-01, and each later value adds six months (value *v* ↔ 2016-07-01 + (*v* − 1) × 6 months). Each six-monthly release adds one value (the July 2026 release has values 1–21).

The provider keeps only the latest release, so the current one is looked up at run time from MindEarth's STAC catalog, and the release used is recorded next to the clipped raster (`wsf/<city>_wsf.json`). The clipped raster is reprojected to the analysis CRS (nearest neighbour) so pixel counts translate directly to area.

[World Settlement Footprint Tracker. Streamed from `source.coop/mindearth/wsf`.]{.small .text-muted}

### 3.2. Establish each segment's baseline

We define urban areas (group blocks) following research from CIESIN (Segments V2); any polygon layer can be supplied with `--segments`. Buildings are assigned to the segment containing their interior point. Segment IDs are taken from a numeric `ID_SEG`/`segment_id` column (or `--segments-id-field`); text IDs such as H3 indexes are kept as attributes and an integer `segment_id` is assigned.

For every footprint from step 2, we assign a WSF epoch:

1. **Footprint:** the most common non-zero epoch among all WSF pixels the footprint touches (ties go to the earliest epoch).
2. **Nearest:** if none of those pixels is built-up, the epoch of the nearest built-up pixel within **10 m** (`--max-distance`).
3. **None:** otherwise, no epoch (0).

The method used and the distance are recorded per building (`wsf_method`, `wsf_dist_m`) in the `buildings_wsf` layer of `best_available_footprints_cleaned.gpkg`. Within each segment, the baseline is the **lower quartile** of the WSF epoch among its own buildings with an epoch — the point below which the oldest quarter of the segment's *currently mapped* building stock sits. This is a per-segment reference point rather than a single city-wide one because footprints were captured at different times in different parts of a city: an area built and mapped after 2016 gets a later baseline, so growth its footprints already capture is not counted as change. It is reported as `baseline_epoch` and as a decimal year (`baseline_year`, e.g. epoch 1 = 2016.5).

*Why lower quartile, and why epoch 1 dominates in practice:* epoch 1 covers everything built before monitoring began in mid-2016, regardless of whether that was 1990 or 2015. In the cities tested so far, every segment's buildings include enough pre-2016 development that the lower quartile lands on epoch 1. The growth comparison in 3.3 still varies meaningfully by segment even when the baseline epoch does not. Segments are also given a `building_count`, used as a coverage gate in 3.4.

### 3.3. Measure settled-area change

For each urban area, we compare two areas from the same raster:

- **Current settled area:** every pixel ever detected as built-up (epoch 1–20).
- **Baseline settled area:** pixels detected as built-up at or before *that area's own* baseline epoch from 3.2.

We rasterize urban areas onto the same raster grid as the WSF data, then pixel counts are summed by group and compared against each area’s own baseline in a single pass.

### 3.4. Flag outdated segments

An area is flagged when all three hold:

| Condition | Threshold |
|---|---|
| Share of today's settled area that postdates baseline | **> 15%** *(placeholder; 10–25% under consideration)* |
| Absolute settled-area growth since baseline | **> 10,000 m²** |
| Non-trivial existing building footprint coverage | **≥ 10 buildings** *(placeholder)* |

The percentage and coverage thresholds are provisional and will be calibrated; the absolute-area threshold reflects the current specification.

Each segment is also classed as **high** or **low density** from its number of buildings per km² of segment area: high when its density is at or above a threshold, low otherwise. By default the threshold is the median density of the city's segments that contain buildings, so the split is relative to each city; a fixed value can be set with `--density-threshold`. The `review` column combines the two results: **True High Density** or **True Low Density** for flagged segments, and **False** otherwise.

### Outputs

Outputs are written to `<data-root>/<city>/outputs/outdated_segments.gpkg`: segment geometries with `baseline_epoch`, `baseline_year`, `building_count`, `current_settled_m2`, `baseline_settled_m2`, `change_pct`, `change_abs_m2`, the `outdated` flag, `building_density_per_km2`, `density_class`, `review`, and the thresholds used. Intermediate results are kept in `<data-root>/<city>/sources/`:

- `wsf/`: the clipped, reprojected WSF Tracker raster
- `segments/`: segments with baseline, then with settled-area statistics, at each stage

### Hexagon statistics

The stage `5_export_hexagons.py` writes `<data-root>/<city>/outputs/hexagons.gpkg` (layer `hexagons`, WGS84): one row per hexagon (H3 resolution 9, the segments supplied to this step) with the outdated-segment results from `outdated_segments.gpkg` plus building growth and height statistics. Columns that are the same on every row (thresholds, period years) or duplicate another column (`baseline_epoch`, `n_height`) are left out; `outdated_segments.gpkg` keeps them. Buildings are counted in the hexagon that contains their interior point; WSF years are rounded down to whole years.

| Column | Description |
|---|---|
| `n_new_10y`, `n_new_5y` | Buildings first detected as built-up in the last 10 / 5 calendar years, ending at the WSF release's last year (2017–2026 and 2022–2026 for the July 2026 release) |
| `n_no_year`, `pct_no_year` | Buildings with no WSF year, as a count and share |
| `cagr_10y`, `cagr_5y` | Compound annual growth of buildings with a WSF year, (all / pre-period)^(1/years) − 1; empty when fewer than 10 buildings predate the period |
| `pct_new_10y`, `pct_new_5y` | Share of buildings with a WSF year that are new in the period |
| `new_per_km2_10y`, `new_per_km2_5y` | New buildings per km² of hexagon |
| `mean_height_m`, `median_height_m` | Mean and median best available height (`height_best_m`); empty when fewer than 5 buildings have a height |
| `pct_with_height` | Share of buildings with a height |
| `area_km2` | Hexagon area |

Total building count and density are the `building_count` and `building_density_per_km2` columns from `outdated_segments.gpkg`.

### Shared building layer

The last stage (`4_export_buildings.py`) writes the building footprints meant for external users to `<data-root>/<city>/outputs/building_footprints.gpkg`: one layer, `buildings`, in WGS84 (EPSG:4326), with a curated set of columns. Model internals (embeddings, outlier scores, neighbour statistics, per-source raster values) are left out; the full attribute set remains in `best_available_footprints_cleaned.gpkg`.

| Column | Description |
|---|---|
| `building_id` | Building identifier (unique within a run) |
| `source`, `source_id`, `license` | Dataset the geometry comes from (OpenStreetMap, Google Open Buildings, Microsoft ML Buildings, 3D-GloBFP), its original feature ID, and its license |
| `footprint_date`, `footprint_date_basis` | Footprint date and what it means: last OSM edit, 3D-GloBFP 2020 vintage, or unknown |
| `area_m2`, `geometry_confidence` | Footprint area and geometry confidence (1.4) |
| `height_m`, `height_source`, `height_confidence` | Best available height, its source and confidence (1.4) |
| `review_required` | Low geometry confidence, or height sources disagreeing by more than 5 m |
| `google_building_presence` | Google 2.5D building presence, maximum over the footprint |
| `dw_top_class`, `dw_built_probability` | Dynamic World dominant class and "built" probability |
| `embedding_outlier` | Clear AlphaEarth embedding outlier (score ≥ 0.025) |
| `corroborated_3dglobfp` | Overlapped by an independent 3D-GloBFP footprint |
| `building_evidence` | Supporting signals present: `google_presence` (presence ≥ 0.5), `dw_built` (top class built, probability ≥ 0.3), `3dglobfp` (corroborated), `osm_recent` (OSM dated after 2023-06-30). Empty when the footprint was kept only because no cleaning rule matched |
| `wsf_year`, `wsf_method` | Year the location was first detected as built-up by WSF, and how it was assigned (3.2) |
| `segment_id` | Segment the building falls in (links to `outdated_segments.gpkg`) |
