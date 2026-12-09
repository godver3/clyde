"""Early releases from predb.net.

predb.net lists scene releases the moment they are pre'd. When a proper copy
(WEB, BluRay, HDTV...) of a movie or episode that is still waiting for its
release date shows up there, the item is flagged early_release so it is
scraped now instead of on its date. CAM, telesync, screener and similar copies
never count.

Off by default: Settings → Scraping → Predb Early Releases.

If the first scrape finds nothing, the item goes to Sleeping and is searched
again on the normal Sleeping schedule (sleep_duration_minutes, 30 by default,
backing off). When it runs out of wakes, the existing early-release handling
sends it back to Unreleased; this check then flags it again (at most every
REFLAG_SECONDS) while the release is less than KEEP_SECONDS old.
"""
import json
import logging
import os
import re
import time
from datetime import date, datetime

import requests
from PTT import parse_title

from utilities.settings import get_setting

DB_CONTENT_DIR = os.environ.get('USER_DB_CONTENT', '/user/db_content')
STATE_FILE = os.path.join(DB_CONTENT_DIR, 'predb_early_releases.json')

API_URL = 'https://api.predb.net/'
USER_AGENT = 'Clyde'
PAGE_LIMIT = 100
MAX_PAGES = 5
PAGE_DELAY_SECONDS = 2.0
REQUEST_TIMEOUT = 20

KEEP_SECONDS = 2 * 24 * 3600     # how long a seen release can still flag items
REFLAG_SECONDS = 6 * 3600        # gap between flags of the same item

# predb.net sections that hold movies and TV.
_SECTION_PREFIXES = ('TV', 'X264', 'X265', 'BLURAY', 'UHD', 'DVDR', 'XVID', 'MOVIE')

# Sources that mean the movie or episode is really out.
_GOOD_QUALITIES = {
    'WEB', 'WEB-DL', 'WEBRip', 'WEB-DLRip', 'BluRay', 'BluRay REMUX', 'REMUX', 'BDRip', 'BRRip',
    'UHDRip', 'HDTV', 'HDTVRip', 'PDTV', 'DVD', 'DVDRip',
}

# Cinema copies and release fixes. The parser flags most cinema copies as
# trash already; this also covers "HD Pre", hardcoded-sub rips and DCP leaks.
_REJECT_RE = re.compile(
    r'(?<![A-Za-z0-9])(?:HD[ ._-]?Pre|PreDVD\w*|HD[ ._-]?CAM|CAM(?:Rip)?|HD[ ._-]?TS|TS|TC|'
    r'TELESYNC|TELECINE|HD[ ._-]?TC|D?SCR(?:EENER)?|DVDSCR|HC|DCP[ ._-]?Rip|'
    r'SUBPACK|SUBFIX|SUBS|SAMPLEFIX|NFOFIX|DIRFIX|PROOFFIX|SYNCFIX)(?![A-Za-z0-9])',
    re.IGNORECASE)

# Releases that carry the original audio next to a dub.
_DUAL_AUDIO_RE = re.compile(r'(?<![A-Za-z0-9])(?:DL|DUAL|MULTI|MULTi)(?![A-Za-z0-9])', re.IGNORECASE)

_TRAILING_YEAR_RE = re.compile(r'\s*\(?(?:19|20)\d{2}\)?\s*$')


def title_key(title):
    """Compare titles loosely: case, punctuation, '&' and a trailing year ignored."""
    if not title:
        return ''
    t = str(title).lower().replace('&', ' and ').replace("'", '')
    t = re.sub(r'[^a-z0-9]+', ' ', t).strip()
    return _TRAILING_YEAR_RE.sub('', t).strip()


def parse_release(release):
    """Turn a predb.net entry into what matching needs, or None when it doesn't count."""
    name = release.get('release') or ''
    section = (release.get('section') or '').upper()
    if not name or release.get('status', 0) != 0:
        return None  # nuked
    if not section.startswith(_SECTION_PREFIXES):
        return None
    if _REJECT_RE.search(name):
        return None

    parsed = parse_title(name)
    if parsed.get('trash') or parsed.get('quality') not in _GOOD_QUALITIES:
        return None
    languages = parsed.get('languages') or []
    if languages and 'en' not in languages and not parsed.get('dubbed') and not _DUAL_AUDIO_RE.search(name):
        return None  # foreign-language only

    key = title_key(parsed.get('title'))
    if not key:
        return None
    seasons = parsed.get('seasons') or []
    episodes = parsed.get('episodes') or []
    entry = {'id': release.get('id'), 'name': name, 'pretime': release.get('pretime') or time.time(),
             'key': key, 'year': parsed.get('year')}
    if len(seasons) == 1 and len(episodes) == 1:
        entry.update(type='episode', season=seasons[0], episode=episodes[0])
    elif not seasons and not episodes and parsed.get('year'):
        entry.update(type='movie')
    else:
        return None  # packs and year-less movie names are too loose to match on
    return entry


def fetch_new_releases(last_id, session=None, sleep=time.sleep):
    """Releases newer than last_id, newest first, and the id to resume from.

    Stops early on an error or rate limit; then last_id stays put if the gap
    to it wasn't closed, so the next run picks up the rest.
    """
    http = session or requests
    releases, highest = [], last_id
    reached_last = False
    for page in range(1, MAX_PAGES + 1):
        if page > 1:
            sleep(PAGE_DELAY_SECONDS)
        try:
            resp = http.get(API_URL, params={'limit': PAGE_LIMIT, 'page': page},
                            headers={'User-Agent': USER_AGENT}, timeout=REQUEST_TIMEOUT)
        except requests.RequestException as e:
            logging.warning(f"[PREDB] Request failed: {e}")
            break
        if resp.status_code in (403, 429):
            logging.warning(f"[PREDB] predb.net returned HTTP {resp.status_code}; trying again next run.")
            break
        if resp.status_code != 200:
            logging.warning(f"[PREDB] predb.net returned HTTP {resp.status_code}.")
            break
        try:
            payload = resp.json()
        except ValueError:
            logging.warning("[PREDB] predb.net returned invalid JSON.")
            break
        data = payload.get('data') if isinstance(payload, dict) else None
        if not isinstance(data, list) or not data:
            reached_last = True
            break
        for item in data:
            rid = item.get('id') if isinstance(item, dict) else None
            if not isinstance(rid, int) or isinstance(rid, bool):
                continue
            if rid <= last_id:
                reached_last = True
                continue
            releases.append(item)
            highest = max(highest, rid)
        if reached_last:
            break
    if last_id == 0:
        reached_last = True  # first run: start from now, no backlog to close
    if not reached_last:
        # Pages ran out (or failed) before reaching last_id. Keep what was read
        # but resume past it only when the gap is closed.
        if len(releases) >= MAX_PAGES * PAGE_LIMIT:
            logging.info(f"[PREDB] More than {MAX_PAGES * PAGE_LIMIT} new releases since the last run; older ones skipped.")
        else:
            highest = last_id
    return releases, highest


def load_state(path=STATE_FILE):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            state = json.load(f)
        if isinstance(state, dict):
            state.setdefault('last_id', 0)
            state.setdefault('releases', [])
            state.setdefault('flagged', {})
            return state
    except FileNotFoundError:
        pass
    except Exception as e:
        logging.warning(f"[PREDB] Could not read {path}: {e}")
    return {'last_id': 0, 'releases': [], 'flagged': {}}


def save_state(state, path=STATE_FILE):
    tmp = f"{path}.tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(state, f)
        os.replace(tmp, path)
    except Exception as e:
        logging.warning(f"[PREDB] Could not save {path}: {e}")


def _waiting(item, today):
    """True while the item is still held back by its release date."""
    if item.get('state') == 'Unreleased':
        return True
    raw = item.get('release_date')
    if not raw or str(raw).lower() in ('unknown', 'none'):
        return True
    try:
        return datetime.strptime(str(raw), '%Y-%m-%d').date() > today
    except ValueError:
        return True


def _item_keys(item):
    keys = {title_key(item.get('title'))}
    alt = item.get('alternate_title')
    if alt:
        for t in str(alt).split(','):
            keys.add(title_key(t))
    keys.discard('')
    return keys


def _year_check(item, today):
    """How a movie release's year is checked against the item.

    The item's year, or failing that its release date's year, within one year
    either way. Many upcoming movies have neither yet (Batman: Knightfall -
    Part 2 had no year); a waiting movie is new, so then the release must be
    from last year or later.
    """
    for raw in (item.get('year'), str(item.get('release_date') or '')[:4]):
        try:
            year = int(raw)
        except (TypeError, ValueError):
            continue
        if year > 1800:
            return lambda y: abs(y - year) <= 1
    return lambda y: y >= today.year - 1


def match_releases(items, releases, today=None):
    """Pairs of (item, release) where a release is out for an item still waiting."""
    today = today or date.today()
    movies, episodes = {}, {}
    for rel in releases:
        if rel.get('type') == 'movie':
            movies.setdefault(rel['key'], []).append(rel)
        elif rel.get('type') == 'episode':
            episodes.setdefault((rel['key'], rel['season'], rel['episode']), rel)

    matches = []
    for item in items:
        if item.get('early_release') or not _waiting(item, today):
            continue
        found = None
        if item.get('type') == 'movie':
            year_ok = _year_check(item, today)
            for key in _item_keys(item):
                found = next((r for r in movies.get(key, []) if r.get('year') and year_ok(int(r['year']))), None)
                if found:
                    break
        elif item.get('type') == 'episode':
            season, episode = item.get('season_number'), item.get('episode_number')
            if season is None or episode is None:
                continue
            for key in _item_keys(item):
                found = episodes.get((key, int(season), int(episode)))
                if found:
                    break
        if found:
            matches.append((item, found))
    return matches


def _describe(item):
    if item.get('type') == 'episode':
        return f"{item.get('title')} S{int(item.get('season_number') or 0):02d}E{int(item.get('episode_number') or 0):02d}"
    return f"{item.get('title')} ({item.get('year')})"


def check_predb_early_releases(session=None, now=None, items=None, state_path=STATE_FILE):
    """Read new predb.net releases and flag the waiting items they match."""
    if not get_setting('Scraping', 'predb_early_releases', False):
        logging.debug("[PREDB] predb.net early releases check is off")
        return 0

    now = now or time.time()
    state = load_state(state_path)
    new, highest = fetch_new_releases(int(state.get('last_id') or 0), session=session)
    known = {r.get('id') for r in state['releases']}
    added = 0
    for release in new:
        entry = parse_release(release)
        if entry and entry['id'] not in known:
            state['releases'].append(entry)
            known.add(entry['id'])
            added += 1
    state['last_id'] = highest
    state['releases'] = [r for r in state['releases'] if now - float(r.get('pretime') or 0) <= KEEP_SECONDS]
    state['flagged'] = {k: v for k, v in state['flagged'].items() if now - float(v) <= KEEP_SECONDS}

    flagged = 0
    if state['releases']:
        if items is None:
            from database.database_reading import get_all_media_items
            items = get_all_media_items(state=('Unreleased', 'Wanted', 'Sleeping'))
        from database.database_writing import update_media_item
        for item, rel in match_releases(items, state['releases']):
            last = state['flagged'].get(str(item['id']))
            if last and now - float(last) < REFLAG_SECONDS:
                continue
            logging.info(f"[PREDB] Scene release '{rel['name']}' is out for {_describe(item)} "
                         f"(ID {item['id']}); scraping it early.")
            update_media_item(item['id'], early_release=True)
            state['flagged'][str(item['id'])] = now
            flagged += 1

    save_state(state, state_path)
    logging.info(f"[PREDB] {len(new)} new release(s), {added} usable, {len(state['releases'])} kept; "
                 f"{flagged} item(s) flagged for early scraping.")
    return flagged
