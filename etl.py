import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree

import requests
from dotenv import load_dotenv

# CONFIGURATION

ENV_FILE = Path(__file__).with_name(".env")
load_dotenv(dotenv_path=ENV_FILE, override=False)

# The pipelines moved from Azure Blob to AWS S3, so the storage side is now
# pluggable. Everything below this block is storage-agnostic: only listing,
# fetching the boundary, and building an asset href differ between the two.
STORAGE_BACKEND = os.getenv("STORAGE_BACKEND", "s3").lower()

BASE_BLOB_URL = os.getenv("BASE_BLOB_URL")
AZURE_SAS_TOKEN = os.getenv("AZURE_SAS_TOKEN")

S3_BUCKET = os.getenv("S3_BUCKET", "dicratiler")
S3_PREFIX = os.getenv("S3_PREFIX", "dicra-dev/parameters-v3").strip("/")
# The bucket blocks public access; CloudFront is the read path and it honours
# range requests, which COG readers depend on. Never emit a raw s3:// or a
# presigned URL here - presigned URLs expire and would rot the catalogue.
ASSET_BASE_URL = os.getenv("ASSET_BASE_URL", "https://d3jnlkrsl22dlr.cloudfront.net").rstrip("/")

STAC_API = os.getenv("STAC_API", "https://stac-server.dev2prod.co")
STAC_TOKEN = os.getenv("STAC_TOKEN")

if STORAGE_BACKEND not in ("s3", "azure"):
    raise EnvironmentError("STORAGE_BACKEND must be 's3' or 'azure'")

if STORAGE_BACKEND == "azure":
    if not BASE_BLOB_URL:
        raise EnvironmentError("BASE_BLOB_URL env var is required for STORAGE_BACKEND=azure")
    if not AZURE_SAS_TOKEN:
        raise EnvironmentError("AZURE_SAS_TOKEN env var is required for STORAGE_BACKEND=azure")
    STORAGE_ROOT = BASE_BLOB_URL
else:
    import boto3
    from botocore.config import Config as _BotoConfig
    _s3 = boto3.client("s3", config=_BotoConfig(retries={"max_attempts": 5, "mode": "adaptive"}))
    STORAGE_ROOT = f"{ASSET_BASE_URL}/{S3_PREFIX}"

if not STAC_TOKEN:
    raise EnvironmentError("STAC_TOKEN env var is required")

STAC_HEADERS = {
    "Authorization": f"Bearer {STAC_TOKEN}",
    "Content-Type": "application/json",
}
DEFAULT_PROVIDERS = [
    {
        "name": "Dicra",
        "roles": ["producer", "host"],
        "url": "https://dicra.nabard.org",
    }
]

DATA_DIR = Path(__file__).parent / "data"
MAPPING_FILE = DATA_DIR / "mapping_v2.json"
STATES_FILE = DATA_DIR / "states.json"
CATEGORIES_FILE = DATA_DIR / "categories.json"
SYNC_CACHE_FILE = DATA_DIR / "sync_cache.json"
BOUNDARY_BLOB_KEY = "boundary/india_state_boundary.geojson"

# LOAD MAPPING + STATE GEOMETRY

if not MAPPING_FILE.exists():
    raise FileNotFoundError(" mapping_v2.json missing in /data")

if not STATES_FILE.exists():
    print("[WARN] states.json missing; will rely on boundary geojson for geometry.")
    states_raw = []
else:
    with open(STATES_FILE, "r") as f:
        states_raw = json.load(f)

if not CATEGORIES_FILE.exists():
    print("[WARN] categories.json missing; will synthesize category metadata.")
    categories_raw = []
else:
    with open(CATEGORIES_FILE, "r") as f:
        categories_raw = json.load(f)

STATE_META_BY_ID = {entry.get("id"): entry for entry in states_raw if entry.get("id")}
STATE_META_BY_NAME = {entry.get("name"): entry for entry in states_raw if entry.get("name")}
CATEGORY_META_BY_ID = {entry.get("id"): entry for entry in categories_raw if entry.get("id")}
CATEGORY_META_BY_NAME = {entry.get("name"): entry for entry in categories_raw if entry.get("name")}

with open(MAPPING_FILE, "r") as f:
    mapping_payload = json.load(f)

if not isinstance(mapping_payload, dict):
    raise ValueError("mapping_v2.json must be a mapping of state to category mappings")


def normalize_state_key(name):
    """Normalize state names to match boundary source."""
    key = name.upper()
    key = key.replace("&", "AND")
    key = key.replace(".", " ")
    key = key.replace("ISLANDS", "").replace("ISLAND", "")
    key = key.replace("UTTARANCHAL", "UTTARAKHAND")
    key = key.replace("JAMMU & KASHMIR", "JAMMU AND KASHMIR")
    key = " ".join(key.split())
    key = re.sub(r"\s+", "", key)
    return key


def compute_bbox(geom):
    coords = []
    gtype = geom.get("type")
    if gtype == "Polygon":
        coords = geom.get("coordinates", [])
    elif gtype == "MultiPolygon":
        for poly in geom.get("coordinates", []):
            coords.extend(poly)
    else:
        return None
    lons = []
    lats = []
    for ring in coords:
        for lon, lat in ring:
            lons.append(lon)
            lats.append(lat)
    if not lons or not lats:
        return None
    return [min(lons), min(lats), max(lons), max(lats)]


def fetch_boundary_geometry():
    if STORAGE_BACKEND == "azure":
        url = f"{BASE_BLOB_URL}/{BOUNDARY_BLOB_KEY}?{AZURE_SAS_TOKEN}"
        resp = requests.get(url)
        if resp.status_code != 200:
            raise RuntimeError(f"Failed to fetch boundary geojson ({resp.status_code}) from blob storage")
        data = resp.json()
    else:
        body = _s3.get_object(Bucket=S3_BUCKET,
                              Key=f"{S3_PREFIX}/{BOUNDARY_BLOB_KEY}")["Body"].read()
        data = json.loads(body)
    features = data.get("features", [])
    index = {}
    for feat in features:
        # The boundary file names this property "stname" in lower case, while
        # older exports used "STNAME" or "ST_NM". Matching case-sensitively
        # silently produced an empty index and every state then failed to
        # resolve a geometry.
        props = feat.get("properties", {}) or {}
        lower = {str(k).lower(): v for k, v in props.items()}
        st_name = next((lower[k] for k in ("stname", "st_nm", "state", "state_name", "name")
                        if lower.get(k)), None)
        if not st_name:
            continue
        key = normalize_state_key(st_name)
        geom = feat.get("geometry")
        bbox = compute_bbox(geom)
        index[key] = {"geometry": geom, "bbox": bbox, "source_name": st_name}
    # composite UT: Dadra & Nagar Haveli + Daman & Diu
    dh = index.get(normalize_state_key("DADRA AND NAGAR HAVELI"))
    dd = index.get(normalize_state_key("DAMAN AND DIU"))
    if dh and dd:
        geom_list = []
        for part in (dh["geometry"], dd["geometry"]):
            if part["type"] == "Polygon":
                geom_list.append(part["coordinates"])
            elif part["type"] == "MultiPolygon":
                geom_list.extend(part["coordinates"])
        combo_geom = {"type": "MultiPolygon", "coordinates": geom_list}
        combo_bbox = [
            min(dh["bbox"][0], dd["bbox"][0]),
            min(dh["bbox"][1], dd["bbox"][1]),
            max(dh["bbox"][2], dd["bbox"][2]),
            max(dh["bbox"][3], dd["bbox"][3]),
        ]
        combo_key = normalize_state_key("DADRA AND NAGAR HAVELI AND DAMAN AND DIU")
        index[combo_key] = {
            "geometry": combo_geom,
            "bbox": combo_bbox,
            "source_name": "DADRA & NAGAR HAVELI + DAMAN & DIU",
        }
    return index


BOUNDARY_INDEX = fetch_boundary_geometry()


def resolve_state_geometry(state_name):
    if state_name in STATE_META_BY_NAME and STATE_META_BY_NAME[state_name].get("geometry"):
        entry = STATE_META_BY_NAME[state_name]
        return {"geometry": entry["geometry"], "bbox": entry["bbox"]}

    key = normalize_state_key(state_name)
    geom = BOUNDARY_INDEX.get(key)
    if geom:
        return {"geometry": geom["geometry"], "bbox": geom["bbox"]}

    raise ValueError(f"Missing geometry/bbox for state {state_name}. Please update states.json or boundary data.")


def slug_prefixes(slug):
    base = re.sub(r"ddmmyyyy", "", slug, flags=re.IGNORECASE)
    base = re.sub(r"__+", "_", base)
    base = base.replace("aerosol", "aeri")
    base = base.replace("warehouses", "warehouse")
    if not base.endswith("_"):
        base += "_"
    prefixes = {base.lower()}
    m = re.match(r"([a-z0-9]+)_([a-z0-9]+)_", base, flags=re.IGNORECASE)
    if m:
        state_part, ind_part = m.groups()
        prefixes.add(f"{state_part.lower()}_{ind_part.lower()}_")
        prefixes.add(f"{state_part.lower()}_{ind_part.upper()}_")
    return list(prefixes)

def safe_id(name):
    return re.sub(r"[^a-z0-9_-]", "-", name.lower().replace(" ", "-"))


MAPPING = {}
for state_name, payload in mapping_payload.items():
    state_key = state_name.strip()
    state_entry = {}
    rasters = payload.get("raster", {}) or {}
    vector = payload.get("vector", {}) or {}
    district_vec = vector.get("district", {}) or {}
    subdistrict_vec = vector.get("subdistrict", {}) or {}
    point_vec = vector.get("point", {}) or {}
    all_cats = set(rasters) | set(district_vec) | set(subdistrict_vec) | set(point_vec)
    for cat in all_cats:
        state_entry[cat] = {
            "raster": rasters.get(cat),
            "district": district_vec.get(cat),
            "subdistrict": subdistrict_vec.get(cat),
            "point": point_vec.get(cat),
        }
        # augment category metadata if missing
        if cat not in CATEGORY_META_BY_NAME:
            CATEGORY_META_BY_NAME[cat] = {
                "id": safe_id(cat),
                "name": cat,
                "description": f"Category datasets and supporting assets for {cat}.",
            }
    MAPPING[state_key] = state_entry

STATE_GEOMETRY = {}
for state_name in MAPPING.keys():
    STATE_GEOMETRY[state_name] = resolve_state_geometry(state_name)

SYNC_CACHE = {}
LISTING_KEYS = ("rasters", "district", "subdistrict", "point", "downloads")


def category_description(cat):
    desc = CATEGORY_META_BY_NAME.get(cat, {}).get("description")
    return desc or f"Category datasets and supporting assets for {cat}."


def state_description(state):
    desc = STATE_META_BY_NAME.get(state, {}).get("description")
    if not desc:
        norm = normalize_state_key(state)
        for name, meta in STATE_META_BY_NAME.items():
            if normalize_state_key(name) == norm and meta.get("description"):
                desc = meta["description"]
                break
    return desc or f"State-level datasets and supporting assets for {state}."


def log_op_start(label):
    start_ts = datetime.utcnow().isoformat(timespec="seconds") + "Z"
    print(f"\n===== {label} START [{start_ts}] =====\n")
    return time.perf_counter()


def log_op_end(label, start_clock):
    end_ts = datetime.utcnow().isoformat(timespec="seconds") + "Z"
    duration = time.perf_counter() - start_clock
    print(f"\n===== {label} DONE [{end_ts}] (Duration: {duration:.1f}s) =====\n")


def load_sync_cache():
    """Load cached blob listings from disk into memory."""
    global SYNC_CACHE
    SYNC_CACHE = {}

    if not SYNC_CACHE_FILE.exists():
        return

    with open(SYNC_CACHE_FILE, "r") as f:
        raw = json.load(f)

    for key, val in raw.items():
        state, cat = key.split("|")
        SYNC_CACHE[(state, cat)] = val


def persist_sync_cache():
    """Persist the current in-memory cache to disk."""
    serializable = {f"{s}|{c}": v for (s, c), v in SYNC_CACHE.items()}
    with open(SYNC_CACHE_FILE, "w") as f:
        json.dump(serializable, f, indent=2)


# HELPERS

def _list_azure(prefix):
    """List Azure blob objects using SAS token."""
    url = f"{BASE_BLOB_URL}?restype=container&comp=list&prefix={prefix}&{AZURE_SAS_TOKEN}"
    r = requests.get(url)

    if r.status_code != 200:
        print(f"[LIST ERROR] prefix={prefix}: {r.status_code}")
        return []

    root = ElementTree.fromstring(r.text)
    return [b.find("Name").text for b in root.findall(".//Blob")]


def _list_s3(prefix):
    """List S3 keys, returned relative to S3_PREFIX so both backends agree.

    Paginated: a single page is 1000 keys and several of these prefixes hold
    far more than that, which would silently truncate a collection.
    """
    out = []
    full = f"{S3_PREFIX}/{prefix}" if prefix else f"{S3_PREFIX}/"
    cut = len(S3_PREFIX) + 1
    try:
        for page in _s3.get_paginator("list_objects_v2").paginate(
                Bucket=S3_BUCKET, Prefix=full):
            for obj in page.get("Contents", []):
                if not obj["Key"].endswith("/"):
                    out.append(obj["Key"][cut:])
    except Exception as exc:
        print(f"[LIST ERROR] prefix={prefix}: {exc}")
        return []
    return out


def list_blobs(prefix):
    """Storage-agnostic listing. Paths are relative to the configured root."""
    return _list_azure(prefix) if STORAGE_BACKEND == "azure" else _list_s3(prefix)

def parent_collection_id(category):
    return safe_id(category)


def child_collection_id(category, state):
    return f"{safe_id(state)}-{parent_collection_id(category)}"

def extract_date_from_filename(name):
    """
    Extract a date from filenames.
    Supports:
      - dd-mm-yyyy
      - yyyy-mm-dd
      - yyyymmdd
    Returns ISO date yyyy-mm-dd or None.
    """
    patterns = [
        (r"(\d{2})-(\d{2})-(\d{4})", lambda g: f"{g[2]}-{g[1]}-{g[0]}"),
        (r"(\d{4})-(\d{2})-(\d{2})", lambda g: f"{g[0]}-{g[1]}-{g[2]}"),
        (r"(\d{8})", lambda g: f"{g[0][:4]}-{g[0][4:6]}-{g[0][6:]}"),
    ]
    for pat, formatter in patterns:
        m = re.search(pat, name)
        if m:
            groups = m.groups()
            return formatter(groups)
    return None


def stac_post(url, payload):
    r = requests.post(url, json=payload, headers=STAC_HEADERS)
    print(f"[STAC POST] {payload.get('id')}: {r.status_code}")
    if r.status_code not in (200, 201):
        print(r.text[:400])


def stac_get(url):
    """Authenticated GET."""
    return requests.get(url, headers=STAC_HEADERS)


def format_temporal_interval(date_range):
    start, end = date_range or (None, None)
    if start and not end:
        end = start
    elif end and not start:
        start = end

    return [
        f"{start}T00:00:00Z" if start else None,
        f"{end}T23:59:59Z" if end else None,
    ]


def date_range_from_listing(listing):
    dates = []
    for key in ("rasters", "district", "subdistrict", "point"):
        for path in listing.get(key, []):
            date = extract_date_from_filename(path)
            if date:
                dates.append(date)

    if not dates:
        return (None, None)

    return (min(dates), max(dates))


def map_assets_by_date(paths):
    mapped = {}
    for path in paths or []:
        date = extract_date_from_filename(path)
        if not date:
            continue
        mapped.setdefault(date, []).append(path)
    return mapped


def group_assets_by_year(paths):
    grouped = {}
    for path in paths or []:
        date = extract_date_from_filename(path)
        year = date.split("-")[0] if date else None
        grouped.setdefault(year, []).append(path)
    return grouped


def guess_media_type(path):
    ext = Path(path).suffix.lower()
    if ext in {".tif", ".tiff"}:
        return "image/tiff; application=geotiff"
    if ext == ".geojson":
        return "application/geo+json"
    if ext == ".pmtiles":
        return "application/vnd.pmtiles"
    if ext == ".zarr":
        return "application/vnd+zarr"
    if ext in {".zip", ".7z"}:
        return "application/zip"
    if ext in {".csv"}:
        return "text/csv"
    return "application/octet-stream"


def build_asset_entries(prefix, files, title, roles=None):
    assets = {}
    role_list = roles or ["data"]
    for idx, path in enumerate(files or [], start=1):
        key = prefix if idx == 1 else f"{prefix}-{idx}"
        suffix = f" #{idx}" if idx > 1 else ""
        assets[key] = {
            "href": f"{STORAGE_ROOT}/{path}",
            "type": guess_media_type(path),
            "roles": role_list,
            "title": f"{title}{suffix}".upper(),
        }
    return assets


def combine_assets(*asset_lists):
    merged = []
    seen = set()
    for paths in asset_lists:
        for path in paths or []:
            key = path.lower()
            if key in seen:
                continue
            seen.add(key)
            merged.append(path)
    return merged


def ensure_listing_shape(listing, state, cat, entry):
    """Refresh listings missing newer keys and mark for reload."""
    if listing and all(k in listing for k in LISTING_KEYS):
        return listing, False
    refreshed = fetch_listing(state, cat, entry, force=True)
    refreshed["_needs_load"] = True
    return refreshed, True


def normalize_downloads(downloads):
    normalized = {}
    for year, files in (downloads or {}).items():
        normalized[year] = sorted(files or [])
    return normalized


def listing_changed(old, new):
    if not old:
        return True
    for key in ("rasters", "district", "subdistrict", "point"):
        if sorted(old.get(key, [])) != sorted(new.get(key, [])):
            return True
    if normalize_downloads(old.get("downloads")) != normalize_downloads(new.get("downloads")):
        return True
    return False


def filter_direct_children(file_list, anchor):
    """Return only files that are direct children after `anchor`."""
    direct = []
    for path in file_list:
        if anchor not in path:
            continue
        suffix = path.split(anchor, 1)[1]
        if "/" not in suffix.strip("/"):
            direct.append(path)
    return direct


def extract_year_from_path(path):
    for part in reversed(path.split("/")):
        m = re.search(r"(19|20)\d{2}", part)
        if m:
            return m.group(0)
    return None


def group_downloads_by_year(file_list):
    grouped = {}
    for path in file_list:
        year = extract_year_from_path(path)
        grouped.setdefault(year, []).append(path)
    return grouped


def _list_with_prefixes(base_prefix, slug):
    files = []
    seen = set()
    for pref in slug_prefixes(slug):
        for path in list_blobs(f"{base_prefix}{pref}"):
            key = path.lower()
            if key in seen:
                continue
            seen.add(key)
            files.append(path)
    return sorted(files)


def fetch_listing(state, cat, entry, force=False, detect_updates=False):
    key = (state, cat)
    cached = SYNC_CACHE.get(key)

    needs_fetch = (
        force
        or detect_updates
        or not cached
        or (cached and not all(k in cached for k in LISTING_KEYS))
    )

    if not needs_fetch and cached:
        return (cached, False) if detect_updates else cached

    rasters = []
    if entry.get("raster"):
        rasters = _list_with_prefixes("parameters-v3/raster/", entry["raster"])

    district = []
    if entry.get("district"):
        district = _list_with_prefixes("parameters-v3/vector/district/", entry["district"])

    subdistrict = []
    if entry.get("subdistrict"):
        subdistrict = _list_with_prefixes("parameters-v3/vector/subdistrict/", entry["subdistrict"])

    point = []
    point_slug = entry.get("point") or entry.get("district") or entry.get("raster")
    if point_slug:
        point = _list_with_prefixes("parameters-v3/vector/point/", point_slug)

    listing = {
        "rasters": rasters,
        "district": district,
        "subdistrict": subdistrict,
        "point": point,
        "downloads": {},
    }
    if cached and cached.get("_needs_load"):
        listing["_needs_load"] = cached["_needs_load"]

    SYNC_CACHE[key] = listing
    changed = listing_changed(cached, listing)
    if detect_updates:
        return listing, changed
    return listing


def aggregate_category_date_range(cat):
    min_date = None
    max_date = None

    for state, categories in MAPPING.items():
        entry = categories.get(cat)
        if entry is None:
            continue

        listing = fetch_listing(state, cat, entry)
        start, end = date_range_from_listing(listing)

        if start:
            min_date = start if not min_date else min(min_date, start)
        if end:
            max_date = end if not max_date else max(max_date, end)

    return (min_date, max_date)


# COLLECTIONS

def children_for_category(cat):
    """Return unique child collection IDs for this category across states."""
    children = {
        child_collection_id(cat, state)
        for state, categories in MAPPING.items()
        if cat in categories
    }
    return sorted(children)


def create_parent_collection(cat, children=None, date_range=None):
    parent_id = parent_collection_id(cat)
    cat_desc = category_description(cat).rstrip(".")

    if stac_get(f"{STAC_API}/collections/{parent_id}").status_code == 200:
        print(f"[SKIP] Parent exists: {parent_id}")
        return parent_id

    children = children or []
    interval = format_temporal_interval(date_range)
    payload = {
        "id": parent_id,
        "type": "Collection",
        "stac_version": "1.0.0",
        "title": f"{cat} Dataset".upper(),
        "description": (
            f"{cat_desc}. Provides the federated inventory of raster time-series, "
            "vector overlays, and supporting metadata maintained for downstream platforms."
        ),
        "extent": {
            "spatial": {"bbox": [[60, 5, 100, 40]]},
            "temporal": {"interval": [interval]},
        },
        "providers": DEFAULT_PROVIDERS,
        "links": [
            {"rel": "root", "href": STAC_API},
            {"rel": "self", "href": f"{STAC_API}/collections/{parent_id}"},
        ]
        + [{"rel": "child", "href": f"{STAC_API}/collections/{child}"} for child in children],
        "license": "CC-BY-4.0",
    }

    stac_post(f"{STAC_API}/collections", payload)
    return parent_id


def create_child_collection(cat, state, date_range=None):
    parent_id = parent_collection_id(cat)
    child_id = child_collection_id(cat, state)
    cat_desc = category_description(cat).rstrip(".")
    state_desc = state_description(state).rstrip(".")

    if stac_get(f"{STAC_API}/collections/{child_id}").status_code == 200:
        print(f"[SKIP] Child exists: {child_id}")
        return child_id

    interval = format_temporal_interval(date_range)
    payload = {
        "id": child_id,
        "type": "Collection",
        "title": f"{state} · {cat}".upper(),
        "description": (
            f"{cat_desc} in {state}. {state_desc}. "
            "Publishes the curated raster series together with district and sub-district "
            "vector overlays for analytics and integration workloads."
        ),
        "stac_version": "1.0.0",
        "extent": {
            "spatial":{"bbox":[STATE_GEOMETRY[state]["bbox"]]},
            "temporal": {"interval": [interval]},
        },
        "providers": DEFAULT_PROVIDERS,
        "license": "CC-BY-4.0",
        "links": [
            {"rel": "parent", "href": f"{STAC_API}/collections/{parent_id}"},
            {"rel": "root", "href": STAC_API},
        ],
    }

    stac_post(f"{STAC_API}/collections", payload)
    return child_id


# ITEMS (ONE PER DATE)

def create_items_for_category_state(cat, state, entry, listing=None):
    print(f"\n[ITEMS] {state}/{cat}")

    geom = STATE_GEOMETRY[state]["geometry"]
    bbox = STATE_GEOMETRY[state]["bbox"]
    child_id = child_collection_id(cat, state)
    listing = listing or fetch_listing(state, cat, entry)
    raster_map = map_assets_by_date(listing.get("rasters"))
    district_map = map_assets_by_date(listing.get("district"))
    subdistrict_map = map_assets_by_date(listing.get("subdistrict"))
    point_map = map_assets_by_date(listing.get("point"))
    downloads = listing.get("downloads", {})
    district_year_map = group_assets_by_year(listing.get("district"))
    subdistrict_year_map = group_assets_by_year(listing.get("subdistrict"))
    point_year_map = group_assets_by_year(listing.get("point"))

    available_dates = sorted(
        set(raster_map)
        | set(district_map)
        | set(subdistrict_map)
        | set(point_map)
    )

    if not available_dates:
        print("   [WARN] No dated assets discovered; skipping item creation.")
        return

    for date in available_dates:
        item_id = f"{safe_id(cat)}-{safe_id(state)}-{date}"
        year = date.split("-")[0]

        if stac_get(f"{STAC_API}/collections/{child_id}/items/{item_id}").status_code == 200:
            print(f"[SKIP] Item exists: {item_id}")
            continue

        item = {
            "id": item_id,
            "type": "Feature",
            "stac_version": "1.0.0",
            "collection": child_id,
            "providers": DEFAULT_PROVIDERS,
            "geometry": geom,
            "bbox": bbox,
            "properties": {
                "datetime": f"{date}T00:00:00Z",
                "state": state,
                "category": cat,
            },
            "assets": {},
        }

        raster_assets = raster_map.get(date)
        district_assets = combine_assets(
            district_map.get(date),
            district_year_map.get(year),
            district_year_map.get(None),
        )
        subdistrict_assets = combine_assets(
            subdistrict_map.get(date),
            subdistrict_year_map.get(year),
            subdistrict_year_map.get(None),
        )
        point_assets = combine_assets(
            point_map.get(date),
            point_year_map.get(year),
            point_year_map.get(None),
        )

        if not district_assets and listing.get("district"):
            district_assets = listing.get("district")
        if not subdistrict_assets and listing.get("subdistrict"):
            subdistrict_assets = listing.get("subdistrict")
        if not point_assets and listing.get("point"):
            point_assets = listing.get("point")

        item["assets"].update(build_asset_entries("raster", raster_assets, "Raster"))
        item["assets"].update(
            build_asset_entries("district", district_assets, "District boundary")
        )
        item["assets"].update(
            build_asset_entries("subdistrict", subdistrict_assets, "Sub-district boundary")
        )
        item["assets"].update(
            build_asset_entries("point", point_assets, "Point data")
        )

        download_files = combine_assets(
            downloads.get(year),
            downloads.get(None),
        )
        if download_files:
            item["assets"].update(
                build_asset_entries(
                    f"download-{year}",
                    download_files,
                    "download",
                    roles=["data", "download"],
                )
            )

        stac_post(f"{STAC_API}/collections/{child_id}/items", item)


# COMMAND: SYNC-DATA

def cmd_sync_data(force=False):
    start_clock = log_op_start("SYNC DATA")

    load_sync_cache()
    updated = 0
    for state, categories in MAPPING.items():
        print(f"\n### STATE: {state}")

        for cat, entry in categories.items():
            key = (state, cat)
            exists = key in SYNC_CACHE
            listing, changed = fetch_listing(
                state,
                cat,
                entry,
                force=force or not exists,
                detect_updates=True,
            )

            if force:
                status = "[force]"
            elif not exists:
                status = "[new]"
            elif changed:
                status = "[updated]"
            else:
                status = "[cached]"
            print(f"Sync: {state}/{cat} {status}")

            if force or not exists or changed:
                listing["_needs_load"] = True
                updated += 1
            else:
                listing.setdefault("_needs_load", False)

    persist_sync_cache()

    print(f"\n[CACHE SAVED] to {SYNC_CACHE_FILE}")
    if not updated and not force:
        print("[INFO] No new mappings required syncing. Use -f to refresh everything.")
    log_op_end("SYNC DATA", start_clock)


# COMMAND: INIT-COLLECTIONS

def cmd_init_collections():
    start_clock = log_op_start("INIT COLLECTIONS")

    load_sync_cache()
    seen_parents = set()
    parent_range_cache = {}
    children_cache = {}

    for state, categories in MAPPING.items():
        print(f"\n### STATE: {state}")

        for cat, entry in categories.items():
            parent_id = parent_collection_id(cat)
            if parent_id not in seen_parents:
                children = children_cache.setdefault(cat, children_for_category(cat))
                parent_range = parent_range_cache.setdefault(cat, aggregate_category_date_range(cat))
                create_parent_collection(cat, children, parent_range)
                seen_parents.add(parent_id)

            listing = fetch_listing(state, cat, entry)
            child_range = date_range_from_listing(listing)
            create_child_collection(cat, state, child_range)

    log_op_end("INIT COLLECTIONS", start_clock)


# COMMAND: LOAD-DATA

def cmd_load_data(force=False):
    start_clock = log_op_start("LOAD DATA")

    load_sync_cache()
    if not SYNC_CACHE:
        print("[WARN] No sync cache found; listings will be fetched live.")

    parent_range_cache = {}
    children_cache = {}
    processed = 0
    initial_cache_keys = set(SYNC_CACHE.keys())

    for state, categories in MAPPING.items():
        print(f"\n=== STATE: {state} ===")

        for cat, entry in categories.items():
            key = (state, cat)
            children = children_cache.setdefault(cat, children_for_category(cat))
            parent_range = parent_range_cache.setdefault(cat, aggregate_category_date_range(cat))
            create_parent_collection(cat, children, parent_range)

            listing = SYNC_CACHE.get(key)
            if not listing:
                listing = fetch_listing(state, cat, entry, force=True)
                listing["_needs_load"] = True
                SYNC_CACHE[key] = listing
            elif key not in initial_cache_keys:
                listing["_needs_load"] = True
            else:
                listing, upgraded = ensure_listing_shape(listing, state, cat, entry)
                if upgraded:
                    SYNC_CACHE[key] = listing

            child_range = date_range_from_listing(listing)
            needs_load = force or listing.get("_needs_load", False)

            if not needs_load:
                print(f"   [SKIP] {state}/{cat} already loaded. Use -f to refresh.")
                continue

            create_child_collection(cat, state, child_range)
            create_items_for_category_state(cat, state, entry, listing)
            listing["_needs_load"] = False
            processed += 1

    persist_sync_cache()

    if not processed and not force:
        print("[INFO] No pending datasets required loading. Use -f to force a full load.")
    log_op_end("LOAD DATA", start_clock)


# MAIN

def parse_commands(args):
    commands = []
    i = 0
    while i < len(args):
        arg = args[i]
        force = False
        base = None

        if arg in {"sync-data", "load-data", "init-collections", "publish"}:
            base = arg
            if i + 1 < len(args) and args[i + 1] in {"-f", "--force"}:
                force = True
                i += 1
        elif arg in {"sync-data-f", "sync-data-force"}:
            base = "sync-data"
            force = True
        elif arg in {"load-data-f", "load-data-force"}:
            base = "load-data"
            force = True
        elif arg in {"publish-f", "publish-force", "run-all", "run-all-f"}:
            base = "publish"
            force = arg in {"publish-f", "publish-force", "run-all-f"}
        else:
            print(f"[WARN] Ignoring unknown argument: {arg}")

        if base:
            commands.append((base, force))
        i += 1

    return commands


def cmd_publish(force=False):
    start_clock = log_op_start("PUBLISH (SYNC + LOAD)")
    cmd_sync_data(force=force)
    cmd_load_data(force=force)
    log_op_end("PUBLISH (SYNC + LOAD)", start_clock)


def main():
    args = sys.argv[1:]
    if not args:
        print("\nUsage:")
        print("  python etl.py sync-data [-f]")
        print("  python etl.py init-collections")
        print("  python etl.py load-data [-f]")
        print("  python etl.py publish [-f]")
        print("  python etl.py sync-data load-data")
        print("  python etl.py sync-data -f load-data -f\n")
        return

    for cmd, force in parse_commands(args):
        if cmd == "sync-data":
            cmd_sync_data(force=force)
        elif cmd == "init-collections":
            cmd_init_collections()
        elif cmd == "load-data":
            cmd_load_data(force=force)
        elif cmd == "publish":
            cmd_publish(force=force)

    print("\n===== ETL COMPLETE =====\n")


if __name__ == "__main__":
    main()
