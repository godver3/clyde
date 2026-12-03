"""Does a usenet release title name this album, and how good is it?"""

import re
import unicodedata
from typing import List, Optional

_VIDEO = re.compile(r'\b(x26[45]|h ?26[45]|hevc|xvid|dvdrip|bdrip|web ?rip|1080[pi]|2160p|720p|480p|dvd|mvid|epub|pdf|stems)\b')
# Words that may follow the album title without making it another album.
_QUALIFIERS = set('ltd limited deluxe edition expanded remaster remastered reissue anniversary special bonus tracks track '
                  'explicit clean version us uk eu jp japan advance promo retail digipak cd lp ep album web vinyl cdr '
                  'flac mp3 m4a aac alac wav 24bit 16bit 24 16 bit khz hi res hires lossless v0 320 320kbps 256 kbps cbr vbr bd '
                  'sacd digital download proper repack reissued the of and complete full'.split())
_MARK = re.compile(r'^((19|20)\d\d|\d?cd|\d?lp|web|flac|mp3|24bit|16bit|vinyl|v0|320|320kbps|m4a|alac)$')


def normalize(text: str) -> List[str]:
    t = unicodedata.normalize('NFKD', text or '')
    t = ''.join(c for c in t if not unicodedata.combining(c)).lower()
    t = re.sub(r"['’`´]", '', t).replace('&', ' and ')
    return re.sub(r'[\W_]+', ' ', t).split()


def _find(hay: List[str], needle: List[str], start: int = 0) -> int:
    for i in range(start, len(hay) - len(needle) + 1):
        if hay[i:i + len(needle)] == needle:
            return i
    return -1


def matches(release: str, artist: str, album: str) -> bool:
    words, a, b = normalize(release), normalize(artist), normalize(album)
    if not a or not b or _VIDEO.search(' '.join(words)):
        return False
    if a[0] == 'the' and len(a) > 1 and _find(words, a) < 0:
        a = a[1:]
    at = _find(words, a)
    if at < 0 or at > 3:  # "[01/12] Artist - Album" at most
        return False
    i = at + len(a)
    while i < len(words) and re.fullmatch(r'(19|20)\d\d', words[i]) and words[i:i + len(b)] != b:
        i += 1  # "Artist - 2008 - Album"
    if words[i:i + len(b)] != b:
        return False
    for w in words[i + len(b):]:  # "Ghosts V" is not "Ghosts"
        if _MARK.match(w):
            return True
        if w not in _QUALIFIERS:
            return False
    return True


def quality(release: str) -> str:
    w = ' '.join(normalize(release))
    if re.search(r'\b(flac|alac|lossless)\b', w):
        return 'hires' if re.search(r'\b24 ?bit|\b24 ?(44|48|88|96|176|192)|\b2496\b', w) else 'flac'
    return 'mp3'


def pick_songs(files: List[str], tracks: List[dict], only: List[str]) -> Optional[List[str]]:
    """The files of the songs in `only`, or None when one can't be told apart."""
    out, files = [], sorted(files)
    names = [normalize(re.sub(r'\.\w+$', '', f.replace('\\', '/').rsplit('/', 1)[-1])) for f in files]
    for title in only:
        want = normalize(title)
        ends = [i for i, n in enumerate(names) if want and n[-len(want):] == want]
        hits = ends or [i for i, n in enumerate(names) if want and _find(n, want) >= 0]
        if len(hits) != 1:
            at = [i for i, t in enumerate(tracks) if t['title'] == title]
            if len(files) != len(tracks) or len(at) != 1:
                return None
            hits = at  # same track count: go by position
        out.append(files[hits[0]])
    return out


_ORDER = {'flac': ('flac', 'hires', 'mp3'), 'hires': ('hires', 'flac', 'mp3'), 'mp3': ('mp3', 'flac', 'hires')}
_MIN_MB_PER_TRACK = {'flac': 6, 'hires': 12, 'mp3': 1.5}


def rank(results: List[dict], artist: str, album: str, tracks: int = 0, prefer: str = 'flac',
         tried: Optional[list] = None) -> List[dict]:
    """Matching releases, best first. Incomplete posts (too small for the track count) are left out."""
    order, out, seen = _ORDER.get(prefer, _ORDER['flac']), [], set(tried or [])
    for r in results:
        name, mb = r.get('name') or '', (r.get('bytes') or 0) / 1e6
        q = quality(name)
        key = f'{name}|{round(mb)}'
        if key in seen or not matches(name, artist, album) or mb < _MIN_MB_PER_TRACK[q] * max(1, tracks) * 0.5:
            continue
        seen.add(key)
        out.append({**r, 'quality': q, 'key': key})
    return sorted(out, key=lambda r: order.index(r['quality']))
