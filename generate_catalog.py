"""Generate the root-only STAC catalog using live API metadata."""

import json
import os
from pathlib import Path
from typing import Any

import requests

STAC_API = os.getenv("STAC_API", "https://dicra.nabard.org/api-stac")
STAC_TOKEN = os.getenv("STAC_TOKEN")

DEFAULT_PARENT_CATALOG = {
    "stac_version": "1.0.0",
    "type": "Catalog",
    "id": "stac-stac-root",
    "title": "DICRA STAC SERVER",
    "description": "",
    "conformsTo": [
        "https://api.stacspec.org/v1.0.0/core",
        "https://api.stacspec.org/v1.0.0/item-search",
    ],
    "links": [
        {
            "rel": "search",
            "type": "application/geo+json",
            "href": "https://dicra.nabard.org/api-stac/search",
            "method": "GET",
        },
        {
            "rel": "about",
            "href": "https://dicra.nabard.org/api-stac/api.html",
            "type": "text/html",
            "title": "API Documentation",
        },
    ],
}

DEFAULT_CHILD_LINKS = [

]


def build_description(links: list[dict]) -> str:
    """Create a short multiline description listing each child collection."""
    lines = ["Hierarchical catalog for DICRA vegetation products:"]
    for link in links:
        if link.get("rel") != "child":
            continue
        title = link.get("title", "Unnamed")
        detail = link.get("description", "See collection details")
        lines.append(f"- {title}")
    return "\n".join(lines)


def stac_headers() -> dict[str, str]:
    headers: dict[str, str] = {}
    if STAC_TOKEN:
        headers["Authorization"] = f"Bearer {STAC_TOKEN}"
    return headers


def fetch_parent_catalog() -> dict[str, Any]:
    """Pull the latest root catalog from the STAC API."""
    response = requests.get(STAC_API, headers=stac_headers(), timeout=30)
    response.raise_for_status()
    return response.json()


def _parent_collections(collections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return collections that advertise exactly one parent link; fall back otherwise."""
    parents = []
    for coll in collections:
        parent_links = [
            link for link in coll.get("links", []) if link.get("rel") == "parent"
        ]
        if len(parent_links) == 1:
            parents.append(coll)
    return parents or collections


def fetch_child_collections() -> list[dict[str, Any]]:
    """Fetch parent collections from the STAC API and emit child link metadata."""
    response = requests.get(
        f"{STAC_API}/collections", headers=stac_headers(), timeout=30
    )
    response.raise_for_status()
    collections = _parent_collections(response.json().get("collections", []))
    child_links = []
    for coll in collections:
        coll_id = coll.get("id")
        if not coll_id:
            continue
        child_links.append(
            {
                "rel": "child",
                "href": f"{STAC_API}/collections/{coll_id}",
                "title": coll.get("title") or coll_id.upper(),
                "description": coll.get("description")
                or "See collection details",
            }
        )
    return child_links


def write_parent_catalog(destination: Path) -> Path:
    """Serialize the parent catalog JSON to the given destination path."""
    # try:
    #     catalog = fetch_parent_catalog()
    #     print(f"Fetched parent catalog from {STAC_API}")
    # except requests.RequestException as exc:
    #     print(f" Falling back to defaults because STAC fetch failed: {exc}")
    #     catalog = DEFAULT_PARENT_CATALOG.copy()

    try:
        catalog=DEFAULT_PARENT_CATALOG
        child_links = fetch_child_collections()
        print(f"Fetched {len(child_links)} collections from API")
    except requests.RequestException as exc:
        print(
            " Falling back to parent-provided child links because "
            f"collection listing failed: {exc}"
        )




    other_links = [
        link for link in catalog.get("links", []) if link.get("rel") != "child"
    ]
    catalog["links"] = child_links + other_links
    catalog["description"] = build_description(child_links)
    destination.write_text(json.dumps(catalog, indent=2))
    return destination


if __name__ == "__main__":
    dest = Path("catalog.json")
    write_parent_catalog(dest)
    print(f"Wrote STAC parent catalog to {dest.resolve()}")
