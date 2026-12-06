"""Shared "plex_collection" block for content source types.

MDBList, Trakt Lists, Scrob Lists, Floppy Lists and Adaptive List define their
own copies (their sort choices differ). Every other source type that the
content source runner fetches uses this one.
"""

import copy

_DEFAULT_SORT_CHOICES = ["default", "title", "year", "release_date", "collected_at", "runtime", "random"]

KEEP_WHEN_REMOVED_FIELD = {
    "type": "boolean",
    "description": "Keep collected items in the collection after they leave the source (for example a watchlist that drops items once they are collected). Items still leave the collection when they leave the library.",
    "default": False,
}


def plex_collection_block(keep_when_removed: bool) -> dict:
    """Return a fresh plex_collection schema block.

    keep_when_removed sets the default of the keep_when_removed field: True for
    watchlists and requests, which empty out as items get collected; False for
    lists and collections, which the Plex collection mirrors.
    """
    keep_field = copy.deepcopy(KEEP_WHEN_REMOVED_FIELD)
    keep_field["default"] = bool(keep_when_removed)
    return {
        "type": "dict",
        "description": "Configure a Plex collection built from this source's collected items",
        "default": {},
        "schema": {
            "enabled": {
                "type": "boolean",
                "description": "Enable automatic Plex collection management for this source",
                "default": False
            },
            "collection_name": {
                "type": "string",
                "description": "Collection name. Defaults to the source display name. For mixed (Movies+Shows) sources, ' Movies' and ' Shows' suffixes are added automatically unless overridden below.",
                "default": ""
            },
            "collection_name_movies": {
                "type": "string",
                "description": "Override collection name for movies in a mixed source. Leave empty to use auto-suffix.",
                "default": ""
            },
            "collection_name_shows": {
                "type": "string",
                "description": "Override collection name for shows in a mixed source. Leave empty to use auto-suffix.",
                "default": ""
            },
            "keep_when_removed": keep_field,
            "sort_prefix": {
                "type": "string",
                "description": "Prefix added to the sort title so the collection sorts to the top in Plex (e.g. '!' gives '!My List'). Leave empty to use the collection name as-is.",
                "default": "!!!!"
            },
            "sort_by": {
                "type": "string",
                "description": "Sort order for items in the Plex collection. Default uses the source order, then items kept after leaving the source, newest collected first.",
                "default": "default",
                "choices": list(_DEFAULT_SORT_CHOICES)
            },
            "sort_how": {
                "type": "string",
                "description": "Sort direction: asc = ascending, desc = descending.",
                "default": "asc",
                "choices": ["asc", "desc"]
            },
            "poster_design": {
                "type": "integer",
                "description": "Collection poster design (0 = Plex default, 1-8 = custom designs).",
                "default": 0
            },
            "poster_accent": {
                "type": "string",
                "description": "Accent color for the poster (hex, e.g. #E6A800).",
                "default": "#E6A800"
            },
            "poster_eyebrow": {
                "type": "string",
                "description": "Optional eyebrow text shown above the collection title on the poster. Leave blank to hide.",
                "default": ""
            },
            "poster_icon": {
                "type": "string",
                "description": "Icon path for the poster (relative to overlay assets logos folder). Leave blank to use source default.",
                "default": ""
            },
            "libraries": {
                "type": "list",
                "description": "Plex library section keys to sync this collection into. Leave empty to use the first library of each type.",
                "default": []
            }
        }
    }


# Watchlists and requests: items usually drop out once collected, so keep them.
KEEP_BY_DEFAULT = (
    "Trakt Watchlist", "Floppy Watchlist", "Simkl Watchlist",
    "Overseerr", "Silo Requests",
    "My Plex Watchlist", "Other Plex Watchlist", "My Plex RSS Watchlist",
    "My Friends Plex RSS Watchlist", "Plex Friends Watchlist",
    "Friends Trakt Watchlist",
)
# Collections and curated lists: mirror them.
MIRROR_BY_DEFAULT = (
    "Trakt Collection", "Scrob Collection",
    "Special Trakt Lists", "Special Scrob Lists",
)


def add_plex_collection_blocks(types: dict) -> dict:
    """Give every source type in `types` a plex_collection block.

    Types that already define one get the keep_when_removed field (default off,
    so their mirror behaviour is unchanged). Collected and Agregarr are left
    without one: Collected's source is the library itself, and Agregarr items
    are pushed in and never pass through the runner that syncs collections.
    """
    for type_name, fields in types.items():
        if not isinstance(fields, dict):
            continue
        existing = fields.get("plex_collection")
        if isinstance(existing, dict):
            existing.setdefault("schema", {}).setdefault(
                "keep_when_removed", copy.deepcopy(KEEP_WHEN_REMOVED_FIELD))
        elif type_name in KEEP_BY_DEFAULT:
            fields["plex_collection"] = plex_collection_block(True)
        elif type_name in MIRROR_BY_DEFAULT:
            fields["plex_collection"] = plex_collection_block(False)
    return types
