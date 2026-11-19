# USGS 3DEP LiDAR browser

Browse the unsigned `usgs-lidar-public` archive in a terminal or generate a geographic catalog for streaming applications. The archive distributes airborne point clouds as [Entwine Point Tiles](https://entwine.io/en/latest/entwine-point-tile.html). [USGS data access](https://www.usgs.gov/the-national-map-data-delivery/gis-data-download) · [AWS Open Data registry](https://registry.opendata.aws/usgs-lidar/)

## Search without dependencies

Python 3.10 or later suffices for the catalog commands. Catalog generation paginates the S3 listing, reads project manifests with bounded concurrency, and atomically replaces the output after a successful run.

```sh
python3 ept_catalog.py catalog usgs-3dep.json
python3 ept_catalog.py search usgs-3dep.json "OR" --at -122.59 45.58
python3 ept_catalog.py search usgs-3dep.json "OLC Metro"
python3 ept_catalog.py manifest OR_OLCMetro_2019
```

`--at` takes longitude followed by latitude. It searches project bounds, which can include gaps in actual point coverage. Search uses project IDs, so try state abbreviations or part of the published project name. The catalog includes point count, encoding, horizontal and advertised vertical CRS, and WGS84 bounding box when available. Entries without a root manifest remain discoverable with an availability message.

NOCLIP Earth reads this catalog format and loads only the hierarchy pages and compressed tiles needed for the current camera view. Use **Layers → Airborne LiDAR** to preview a survey and **Content Studio → Data Sources → Airborne LiDAR** to add a persistent reference to an overlay.

## Terminal browser and full project downloads

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python usgs_3dep_browser.py
```

Use `/` to filter, the arrows and `Tab` to navigate, `c` to reveal immediate child prefixes, `s` to estimate the selection size, `o` to choose an output directory, and `d` to download. Use `i` to refresh the top-level index. The browser saves index metadata locally and skips existing files with a matching size. Estimate size before downloading entire surveys.

The terminal browser accepts `BUCKET`, `REGION`, `OUT_BASE`, and `INDEX_PATH` environment overrides. The interoperable geographic catalog uses the official unsigned 3DEP archive.
