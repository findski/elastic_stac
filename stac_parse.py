# =========================================
# Colab-ready STAC → Elasticsearch normalizer
# Outputs:
#   /content/stac_items.ndjson
#   /content/stac_assets.ndjson
# =========================================
!pip -q install pystac requests tqdm shapely

import json, math
from pathlib import Path
from urllib.parse import urljoin, quote
from datetime import datetime
import requests
import pystac
from tqdm import tqdm

# ---------- Config ----------
ROOT_HREF = "https://maxar-opendata.s3.amazonaws.com/events/catalog.json"
ITEM_LIMIT = 100   # set to None to process all (can be large!)
OUTPUT_ITEMS = Path("stac_items.ndjson")
OUTPUT_ASSETS = Path("stac_assets.ndjson")

# ---------- Helpers ----------
def normalize_datetime_iso8601(dt_str: str) -> str | None:
    """Return RFC3339 UTC (yyyy-mm-ddThh:mm:ssZ) or None."""
    if not dt_str:
        return None
    s = dt_str.strip()
    # common form seen: "YYYY-MM-DD HH:MM:SSZ"
    if " " in s and "T" not in s and s.endswith("Z"):
        s = s.replace(" ", "T")
    # Basic sanity: keep only up to seconds + Z
    # (If there are fractions/timezones you can enhance here)
    return s

def bbox_centroid(bbox):
    """Return {'lat': ..., 'lon': ...} centroid from [minx, miny, maxx, maxy] or None."""
    if not bbox or len(bbox) != 4:
        return None
    minx, miny, maxx, maxy = bbox
    lon = (minx + maxx) / 2.0
    lat = (miny + maxy) / 2.0
    # clamp if needed
    lat = max(min(lat, 90), -90)
    lon = ((lon + 180) % 360) - 180
    return {"lat": round(lat, 7), "lon": round(lon, 7)}

def resolve_asset_hrefs(item_href: str, assets: dict) -> dict:
    """Convert any relative asset hrefs to absolute, based on the item json href."""
    base_dir = item_href.rsplit("/", 1)[0] + "/"
    resolved = json.loads(json.dumps(assets))  # deep copy
    for k, a in resolved.items():
        if "href" in a:
            a["href"] = urljoin(base_dir, a["href"])
    return resolved

def pick_visual_href(resolved_assets: dict) -> str | None:
    """Prefer 'visual' asset; else first TIFF/COG; else any href."""
    if not resolved_assets:
        return None
    if "visual" in resolved_assets:
        return resolved_assets["visual"].get("href")
    for a in resolved_assets.values():
        mt = (a.get("type") or "").lower()
        href = a.get("href", "")
        if "tiff" in mt or href.lower().endswith((".tif", ".tiff")):
            return href
    for a in resolved_assets.values():
        if "href" in a:
            return a["href"]
    return None

def stac_browser_links(item_href: str, bbox: list | None):
    """Build a STAC Browser item link + a map-anchored variant using bbox centroid."""
    base = "https://radiantearth.github.io/stac-browser/#/external/"
    item_url_quoted = quote(item_href, safe="")
    plain_link = f"{base}{item_url_quoted}"
    map_link = plain_link
    hint = None
    if bbox and len(bbox) == 4:
        minx, miny, maxx, maxy = bbox
        lat = round((miny + maxy) / 2.0, 6)
        lon = round((minx + maxx) / 2.0, 6)
        hint = {"zoom": 14, "lat": lat, "lon": lon}
        map_link = f"{plain_link}?t=0#{hint['zoom']}/{hint['lat']}/{hint['lon']}"
    return plain_link, map_link, hint

def trim_item_for_es(raw_item_json: dict, item_href: str) -> tuple[dict, list[dict]]:
    """
    Return:
      - normalized item doc (flattened, trimmed)
      - list of normalized asset docs (one per asset)
    """
    # Normalize datetime
    props = raw_item_json.get("properties", {}) or {}
    dt = normalize_datetime_iso8601(props.get("datetime"))

    # Resolve assets to absolute hrefs
    assets = resolve_asset_hrefs(item_href, raw_item_json.get("assets", {}) or {})
    visual_href = pick_visual_href(assets)

    # Core identity
    item_id = raw_item_json.get("id")
    collection = raw_item_json.get("collection")

    # Geo
    geometry = raw_item_json.get("geometry")  # WGS84 footprint
    bbox = raw_item_json.get("bbox")
    centroid = bbox_centroid(bbox)

    # Construct handy viewer links
    plain_link, map_link, map_hint = stac_browser_links(item_href, bbox)

    # Build clean item doc
    doc = {
        "id": item_id,
        "collection": collection,

        "datetime": dt,
        "platform": props.get("platform"),
        "gsd": props.get("gsd"),

        "view": {
            "off_nadir": props.get("view:off_nadir"),
            "azimuth": props.get("view:azimuth"),
            "incidence_angle": props.get("view:incidence_angle"),
            "sun_azimuth": props.get("view:sun_azimuth"),
            "sun_elevation": props.get("view:sun_elevation"),
        },
        "tile": {
            "clouds_percent": props.get("tile:clouds_percent"),
            "clouds_area": props.get("tile:clouds_area"),
            "data_area": props.get("tile:data_area"),
        },

        "grid_code": raw_item_json.get("grid:code") or props.get("grid:code"),
        "utm_zone": props.get("utm_zone"),
        "quadkey": props.get("quadkey"),

        # geo fields
        "geometry": geometry,   # store as geo_shape
        "bbox": bbox,           # optionally also geo_shape
        "centroid": centroid,   # geo_point

        # minimal assets (you can add more keys if you need)
        "assets": {
            "visual_href": visual_href,
            "ms_href": (assets.get("ms_analytic") or {}).get("href"),
            "pan_href": (assets.get("pan_analytic") or {}).get("href"),
        },

        "_links": {
            "stac_browser": map_link,   # nice view with map anchor
            "stac_browser_plain": plain_link,
            "item_json": item_href
        }
    }

    # Remove empty dicts/None to keep docs tidy
    def _prune(x):
        if isinstance(x, dict):
            return {k: _prune(v) for k, v in x.items() if v not in (None, {}, [], "")}
        if isinstance(x, list):
            return [ _prune(v) for v in x if v not in (None, {}, [], "") ]
        return x

    doc = _prune(doc)

    # Build per-asset docs (optional index)
    asset_docs = []
    for name, a in (assets or {}).items():
        asset_docs.append(_prune({
            "item_id": item_id,
            "collection": collection,
            "asset_name": name,
            "href": a.get("href"),
            "type": a.get("type"),
            "roles": a.get("roles"),
            "title": a.get("title"),
            # carry a couple of top-level props if you want to facet assets directly
            "platform": props.get("platform"),
            "datetime": dt,
        }))

    return doc, asset_docs

# ---------- Walk catalog and write NDJSON ----------
catalog = pystac.Catalog.from_file(ROOT_HREF)
items_iter = catalog.get_all_items()

num_items, num_assets = 0, 0
with OUTPUT_ITEMS.open("w") as f_items, OUTPUT_ASSETS.open("w") as f_assets:
    for item in tqdm(items_iter, desc="Normalizing STAC items"):
        if ITEM_LIMIT and num_items >= ITEM_LIMIT:
            break

        item_href = item.get_self_href()
        if not item_href:
            continue

        # Pull raw item JSON
        r = requests.get(item_href, timeout=60)
        r.raise_for_status()
        raw = r.json()

        # Normalize
        doc_item, docs_assets = trim_item_for_es(raw, item_href)

        # Write item doc
        f_items.write(json.dumps(doc_item) + "\n")
        num_items += 1

        # Write asset docs
        for adoc in docs_assets:
            f_assets.write(json.dumps(adoc) + "\n")
            num_assets += 1

print(f"Done. Items: {num_items}, Assets: {num_assets}")
print(f"Wrote: {OUTPUT_ITEMS.resolve()}")
print(f"Wrote: {OUTPUT_ASSETS.resolve()}")

# ---------- OPTIONAL: show a sample line ----------
print('\nSample item doc:')
print(open(OUTPUT_ITEMS).readline())
print('\nSample asset doc:')
print(open(OUTPUT_ASSETS).readline())
