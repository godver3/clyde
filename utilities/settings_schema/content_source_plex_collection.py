"""Shared "plex_collection" block for content source types.

MDBList, Trakt Lists, Scrob Lists, Floppy Lists and Adaptive List define their
own copies (their sort choices differ). Every other source type that the
content source runner fetches uses this one.
"""

_DEFAULT_SORT_CHOICES = ["default", "title", "year", "release_date", "collected_at", "runtime", "random"]

def plex_collection_block() -> dict:
    """Return a fresh plex_collection schema block."""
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
            "sort_prefix": {
                "type": "string",
                "description": "Prefix added to the sort title so the collection sorts to the top in Plex (e.g. '!' gives '!My List'). Leave empty to use the collection name as-is.",
                "default": "!!!!"
            },
            "sort_by": {
                "type": "string",
                "description": "Sort order for items in the Plex collection. Default uses the source order; for watchlists and requests, items no longer on the source follow, newest collected first.",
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


# Watchlists and requests: items drop out once collected (Remove when collected)
# or once a request is deleted, so their collection keeps every item the source
# collected until it leaves the library.
KEEP_TYPES = (
    "Trakt Watchlist", "Floppy Watchlist", "Simkl Watchlist",
    "Overseerr", "Silo Requests",
    "My Plex Watchlist", "Other Plex Watchlist", "My Plex RSS Watchlist",
    "My Friends Plex RSS Watchlist", "Plex Friends Watchlist",
    "Friends Trakt Watchlist",
)
# Sources that read several friends' watchlists: can split into one private
# collection per friend (database/plex_collections.sync_per_friend).
PER_FRIEND_TYPES = ("Plex Friends Watchlist",)
# Collections and curated lists: the Plex collection mirrors them.
MIRROR_TYPES = (
    "Trakt Collection", "Scrob Collection",
    "Special Trakt Lists", "Special Scrob Lists",
)


def add_plex_collection_blocks(types: dict) -> dict:
    """Give every source type in `types` a plex_collection block.

    Types that already define one keep it. Collected and Agregarr are left
    without one: Collected's source is the library itself, and Agregarr items
    are pushed in and never pass through the runner that syncs collections.
    """
    for type_name, fields in types.items():
        if not isinstance(fields, dict) or isinstance(fields.get("plex_collection"), dict):
            continue
        if type_name in KEEP_TYPES or type_name in MIRROR_TYPES:
            fields["plex_collection"] = plex_collection_block()
            if type_name in PER_FRIEND_TYPES:
                fields["plex_collection"]["schema"]["per_friend"] = {
                    "type": "boolean",
                    "description": (
                        "One collection per friend instead of one for the whole source, named "
                        "\"<friend>'s Watchlist\" (or \"<Collection Name> (<friend>)\"). Each friend "
                        "only sees their own; you see all of them. A friend needs this server shared "
                        "with them to get one."
                    ),
                    "default": False,
                }
    return types
