import re
from typing import List, Dict, Any, Optional
from scraper.functions.common import round_size, trim_magnet, version_scraper_priority

_BTIH_RE = re.compile(r'urn:btih:([0-9a-zA-Z]{32,40})')

# Only these are filled in from the dropped copy. Everything else (title, size,
# links, source, protocol, guid...) stays the kept copy's own.
_MERGED_FIELDS = ('languages', 'additional_metadata', 'seeders')


def _info_hash(result: Dict[str, Any]) -> str:
    """Lowercased BitTorrent info hash, from the result fields or its magnet."""
    for key in ('info_hash', 'hash'):
        value = result.get(key)
        if isinstance(value, str) and len(value) in (32, 40):
            return value.lower()
    match = _BTIH_RE.search(result.get('magnet') or '')
    return match.group(1).lower() if match else ''


def _seeders(result: Dict[str, Any]) -> int:
    try:
        return int(result.get('seeders') or 0)
    except (TypeError, ValueError):
        return 0


def _priority(result: Dict[str, Any], version_settings: Optional[Dict[str, Any]]) -> int:
    # Scraper priority is set per version (the same number ranking adds).
    return version_scraper_priority(result, version_settings or {})


def _prefer_new(new: Dict[str, Any], old: Dict[str, Any], version_settings) -> bool:
    """True when the new duplicate should replace the kept one.

    Order: the version's scraper priority (the same number ranking adds), then seeders, then the old rule (the copy with more fields).
    Ties keep the first copy.
    """
    for a, b in (
        (_priority(new, version_settings), _priority(old, version_settings)),
        (_seeders(new), _seeders(old)),
        (len(new), len(old)),
    ):
        if a != b:
            return a > b
    return False


def _merge(winner: Dict[str, Any], loser: Dict[str, Any]) -> Dict[str, Any]:
    """Copy of the winner with languages, file name/bingeGroup and seeders filled from the loser.

    Only called when both copies are provably the same torrent/NZB (same hash,
    magnet or NZB URL): a title+size match can be a different torrent, and its
    file name would feed ranking's title similarity and preferred filters.
    """
    merged = dict(winner)
    for key in _MERGED_FIELDS:
        value = loser.get(key)
        if value in (None, '', [], {}):
            continue
        current = merged.get(key)
        if key == 'languages' and isinstance(value, list) and isinstance(current, list):
            merged[key] = current + [v for v in value if v not in current]
        elif key == 'additional_metadata' and isinstance(value, dict) and isinstance(current, dict):
            merged[key] = {**value, **current}
        elif key == 'seeders':
            if _seeders(loser) > _seeders(merged):
                merged[key] = value
        elif current in (None, '', [], {}):
            merged[key] = value
    return merged


def deduplicate_results(results: List[Dict[str, Any]],
                        version_settings: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Merge the same release returned by several scrapers.

    Two results are the same release when they share an info hash, magnet,
    NZB URL, or (torrents only) title + size. The copy from the higher-priority
    scraper is kept (see _prefer_new); for a hash/magnet/NZB URL match, missing
    languages, file name and seeders are filled in from the other copy. Order follows each release's first
    appearance.
    """
    groups: List[Optional[Dict[str, Any]]] = []   # slot -> kept result
    index: Dict[str, int] = {}                     # any identity key -> slot

    for result in results:
        title = (result.get('title') or '').lower()
        keys = []  # strongest identity first
        info_hash = _info_hash(result)
        if info_hash:
            keys.append(f"h:{info_hash}")
        magnet = result.get('magnet') or ''
        if magnet:
            keys.append(f"m:{trim_magnet(magnet)}")
        elif result.get('nzb_url'):
            keys.append(f"n:{result['nzb_url']}")
        if not result.get('nzb_url'):
            # NZBs merge only on the same NZB URL: two indexers often list one
            # release name for different uploads, and both are worth trying
            # (same rule as dedupe_passed_results).
            keys.append(f"ts:{title}_{round_size(result.get('size', ''))}")

        matched = next((k for k in keys if k in index), None)
        if matched is None:
            slot = len(groups)
            groups.append(result)
        else:
            slot = index[matched]
            kept = groups[slot]
            winner, loser = (result, kept) if _prefer_new(result, kept, version_settings) else (kept, result)
            same_item = not matched.startswith('ts:')
            groups[slot] = _merge(winner, loser) if same_item else winner
        # A title+size match may be a different torrent: don't register its hash /
        # magnet, or a later copy of it would be merged (file name, languages) into
        # this group as if it were the same torrent. Only the title+size key is kept.
        register = keys if matched is None or not matched.startswith('ts:') else [k for k in keys if k.startswith('ts:')]
        for k in register:
            index.setdefault(k, slot)

    return [g for g in groups if g is not None]


def normalize_episode_format_for_dedup(episode_format: str) -> str:
    """
    Normalize episode format for deduplication purposes.
    Considers E123 and 123 as the same format.
    """
    if not episode_format:
        return ""
    
    # Remove leading 'E' and leading zeros
    normalized = episode_format.strip()
    if normalized.startswith('E'):
        normalized = normalized[1:]
    
    # Remove leading zeros
    normalized = normalized.lstrip('0')
    
    return normalized


def dedupe_passed_results(results, is_anime=False, episode_formats=None):
    """Final dedup of passed results across searches, keeping order.

    Torrents (and debrid results) merge on their title, as before. NZB
    results merge only when they are the same indexer item (same NZB URL):
    two indexers often list the same release name for different uploads,
    and merging on title alone kept whichever came back first and dropped
    the other upload unseen, sometimes keeping the one already on the
    not-wanted list, which left nothing to try.
    """
    seen = set()
    out = []
    for result in results:
        if result.get('protocol') == 'nzb' and (result.get('nzb_url') or (result.get('parsed_info') or {}).get('guid')):
            result_key = ('nzb', result.get('nzb_url') or result['parsed_info']['guid'])
        elif is_anime and episode_formats:
            # For anime, use normalized episode format for deduplication
            title = result.get('parsed_title', result.get('original_title', ''))
            episode_num = (result.get('parsed_info') or {}).get('episode')
            if episode_num:
                result_key = f"{title.lower()}_{normalize_episode_format_for_dedup(str(episode_num))}"
            else:
                result_key = result.get('original_title', '')
        else:
            result_key = result.get('original_title', '')
        if result_key not in seen:
            seen.add(result_key)
            out.append(result)
    return out
