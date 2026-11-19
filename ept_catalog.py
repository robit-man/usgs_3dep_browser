"""Searchable, geographic inventory of the public 3DEP EPT archive."""

import argparse
import json
import math
import re
import tempfile
import xml.etree.ElementTree as xml
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import urlopen

ORIGIN = "https://usgs-lidar-public.s3.us-west-2.amazonaws.com"
RADIUS = 6378137
PROJECT_KEY = re.compile(r"[A-Za-z0-9_.()+ -]{1,240}")


def read(url, limit=2_000_000):
    for attempt in range(3):
        try:
            with urlopen(url, timeout=20) as response:
                body = response.read(limit + 1)
                if len(body) > limit:
                    raise ValueError(f"Response exceeds {limit} bytes: {url}")
                return body
        except OSError as error:
            if attempt == 2 or isinstance(error, HTTPError) and error.code < 500 and error.code != 429:
                raise


def list_projects():
    projects = set()
    token = None
    while True:
        params = {"list-type": 2, "delimiter": "/"}
        if token:
            params["continuation-token"] = token
        page = xml.fromstring(read(f"{ORIGIN}/?{urlencode(params)}"))
        projects.update(node.text[:-1] for node in page.findall("{*}CommonPrefixes/{*}Prefix"))
        if page.findtext("{*}IsTruncated") != "true":
            return sorted(projects)
        next_token = page.findtext("{*}NextContinuationToken")
        if not next_token or next_token == token:
            raise ValueError("Incomplete S3 listing")
        token = next_token


def project_url(project):
    if not PROJECT_KEY.fullmatch(project) or project in (".", ".."):
        raise ValueError(f"Invalid EPT project key: {project!r}")
    return f"{ORIGIN}/{quote(project, safe='')}/ept.json"


def coverage(metadata):
    x0, y0, z0, x1, y1, z1 = metadata["boundsConforming"]
    if not all(math.isfinite(v) for v in (x0, y0, z0, x1, y1, z1)) or x0 > x1 or y0 > y1 or z0 > z1:
        raise ValueError("Invalid EPT bounds")
    crs = str(metadata.get("srs", {}).get("horizontal", ""))
    if crs == "3857":
        lon = lambda x: math.degrees(x / RADIUS)
        lat = lambda y: math.degrees(math.atan(math.sinh(y / RADIUS)))
        bounds = [lon(x0), lat(y0), lon(x1), lat(y1)]
    elif crs == "4326":
        bounds = [x0, y0, x1, y1]
    else:
        bounds = None
    return [round(v, 6) for v in bounds] if bounds else None


def describe(project):
    url = project_url(project)
    try:
        metadata = json.loads(read(url))
    except HTTPError as error:
        if error.code in (403, 404):
            return {"id": project, "unavailable": "No public root EPT manifest"}
        raise
    return {
        "id": project,
        "bbox": coverage(metadata),
        "points": metadata["points"],
        "encoding": metadata["dataType"],
        "crs": str(metadata.get("srs", {}).get("horizontal", "")),
        "verticalCrs": str(metadata.get("srs", {}).get("vertical", "")),
    }


def build_catalog():
    ids = list_projects()
    with ThreadPoolExecutor(max_workers=6) as executor:
        projects = list(executor.map(describe, ids))
    return {
        "version": 1,
        "provider": "USGS 3DEP",
        "origin": ORIGIN,
        "indexedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "projects": projects,
    }


def write_json(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as temporary:
        name = Path(temporary.name)
        try:
            json.dump(document, temporary, separators=(",", ":"))
            temporary.write("\n")
            temporary.close()
            name.chmod(0o644)
            name.replace(path)
        finally:
            name.unlink(missing_ok=True)


def search(catalog, query, location=None):
    tokens = re.findall(r"[a-z0-9]+", query.lower())
    for project in catalog["projects"]:
        words = re.sub(r"[^a-z0-9]+", " ", project["id"].lower())
        if not all(token in words for token in tokens):
            continue
        bounds = project.get("bbox")
        if location:
            lon, lat = location
            if not bounds or not (bounds[0] <= lon <= bounds[2] and bounds[1] <= lat <= bounds[3]):
                continue
        yield project


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    generate = commands.add_parser("catalog", help="Refresh the catalog from the unsigned public archive")
    generate.add_argument("output", type=Path)
    query = commands.add_parser("search", help="Search a previously generated catalog")
    query.add_argument("catalog", type=Path)
    query.add_argument("query", nargs="?", default="")
    query.add_argument("--at", nargs=2, metavar=("LON", "LAT"), type=float)
    manifest = commands.add_parser("manifest", help="Get the URL of a project's stream manifest")
    manifest.add_argument("project")
    args = parser.parse_args()
    if args.command == "catalog":
        document = build_catalog()
        write_json(args.output, document)
        print(f"{len(document['projects'])} projects written to {args.output}")
    elif args.command == "search":
        document = json.loads(args.catalog.read_text(encoding="utf-8"))
        for project in search(document, args.query, args.at):
            print(json.dumps(project, separators=(",", ":")))
    else:
        print(project_url(args.project))


if __name__ == "__main__":
    main()
