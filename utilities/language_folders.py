"""Language folder rules (File Management, Symlinked/Local mode, off by default).

Send a title to its own type folder by its original language and/or country, e.g.
Korean films to "Korean_Movies", whatever added it. One rule per line:

    languages | countries | anime | movies folder | shows folder

    ko | kr | any | Korean_Movies | Korean_TV_Shows
    hi, pa, te, ta | in | no | Bollywood_Movies |

- languages: ISO 639-1 codes (TMDB original language), comma separated
- countries: country codes, used when the language doesn't match (TMDB's language
  can be wrong or missing); may be blank
- anime: yes / no / any (blank = any)
- a blank folder lets that media type fall through to the normal folders
Lines starting with # are ignored. The first matching rule wins.

A rule's folder replaces the type folder ("Movies"/"TV Shows"), so it only applies
when "Organize by type" is on. A folder picked on the request, or a content source's
custom subfolder, always wins over the rules.
"""
import logging
import os
from typing import List, Optional

from utilities.settings import get_setting

ANIME_VALUES = {'yes': True, 'true': True, 'no': False, 'false': False, 'any': None, '': None}


def _codes(text: str) -> List[str]:
    return [c.strip().lower() for c in (text or '').replace(';', ',').split(',') if c.strip()]


def parse_rules(text) -> List[dict]:
    """Rules from the settings text; malformed lines are skipped with a warning."""
    rules = []
    for n, raw in enumerate(str(text or '').splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        cols = [c.strip() for c in line.split('|')]
        cols += [''] * (5 - len(cols))
        if len(cols) > 5:
            logging.warning(f"[LanguageFolders] Rule line {n} has more than 5 columns; skipped: {line!r}")
            continue
        langs, countries, anime, movies, shows = cols
        anime = anime.lower()
        if anime not in ANIME_VALUES:
            logging.warning(f"[LanguageFolders] Rule line {n}: anime must be yes, no or any; skipped: {line!r}")
            continue
        rule = {'languages': _codes(langs), 'countries': _codes(countries), 'anime': ANIME_VALUES[anime],
                'movies_folder': movies, 'shows_folder': shows, 'line': n}
        if not rule['languages'] and not rule['countries']:
            logging.warning(f"[LanguageFolders] Rule line {n} has no language or country; skipped: {line!r}")
            continue
        if not movies and not shows:
            logging.warning(f"[LanguageFolders] Rule line {n} has no folder; skipped: {line!r}")
            continue
        rules.append(rule)
    return rules


def match_rule(rules: List[dict], media_type: str, language: Optional[str], country: Optional[str],
               is_anime: bool) -> Optional[dict]:
    """First rule that matches and has a folder for this media type, as {'folder', 'rule'}."""
    language = (language or '').strip().lower()
    country = (country or '').strip().lower()
    for rule in rules:
        if rule['anime'] is not None and rule['anime'] != bool(is_anime):
            continue
        if not ((language and language in rule['languages']) or (country and country in rule['countries'])):
            continue
        folder = rule['movies_folder'] if media_type == 'movie' else rule['shows_folder']
        if folder:
            return {'folder': folder, 'rule': rule}
    return None


def enabled_rules() -> List[dict]:
    if not get_setting('File Management', 'enable_language_folder_rules', False):
        return []
    return parse_rules(get_setting('File Management', 'language_folder_rules', ''))


def linked_paths(item: dict) -> List[str]:
    """Where this title's rows (any version, any episode) are already linked."""
    imdb_id, tmdb_id = item.get('imdb_id'), item.get('tmdb_id')
    if (not imdb_id or imdb_id == 'tt0000000') and not tmdb_id:
        return []
    row_type = 'movie' if item.get('type') == 'movie' else 'episode'
    key, val = ('imdb_id', imdb_id) if imdb_id and imdb_id != 'tt0000000' else ('tmdb_id', str(tmdb_id))
    try:
        from database.core import get_db_connection
        conn = get_db_connection()
        try:
            rows = conn.execute(
                f"SELECT location_on_disk FROM media_items WHERE {key} = ? AND type = ? "
                f"AND location_on_disk IS NOT NULL AND location_on_disk != '' LIMIT 200",
                (val, row_type)).fetchall()
        finally:
            conn.close()
        return [r[0] for r in rows if r and r[0]]
    except Exception as e:
        logging.debug(f"[LanguageFolders] Could not read linked paths for {val}: {e}")
        return []


def path_has_folder(path: str, folder: str) -> bool:
    parts = [p for p in str(path).replace('\\', '/').split('/') if p]
    return folder in parts


def folder_for(item: dict, is_anime: bool, rules: Optional[List[dict]] = None) -> Optional[str]:
    """The type folder a language rule gives this item, or None (normal folders).

    A title already linked somewhere keeps that place: the rule only applies if the
    title has no linked rows yet, or they are already in the rule's folder. So a
    running show never splits across two libraries, and an upgrade doesn't move a
    title that was linked before the rule existed."""
    rules = enabled_rules() if rules is None else rules
    if not rules:
        return None
    media_type = 'movie' if item.get('type') == 'movie' else 'show'
    language = None
    if any(r['languages'] for r in rules):
        from utilities.anime_detection import original_language
        language = original_language(item.get('tmdb_id'), item.get('type'))
    hit = match_rule(rules, media_type, language, item.get('country'), is_anime)
    if not hit:
        logging.debug(f"[LanguageFolders] No rule for '{item.get('title')}' (language={language}, "
                      f"country={item.get('country')})")
        return None
    from utilities.local_library_scan import sanitize_filename
    folder = sanitize_filename(hit['folder'])
    existing = linked_paths(item)
    if existing and not any(path_has_folder(p, folder) for p in existing):
        logging.info(f"[LanguageFolders] '{item.get('title')}' matches rule line {hit['rule']['line']} "
                     f"({folder}) but is already linked elsewhere ({os.path.dirname(existing[0])}); "
                     f"keeping it there")
        return None
    logging.info(f"[LanguageFolders] '{item.get('title')}' -> '{folder}' (rule line {hit['rule']['line']}, "
                 f"language={language}, country={item.get('country')})")
    return folder
