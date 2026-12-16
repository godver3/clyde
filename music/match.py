"""Does a usenet release title name this album, and how good is it?"""

import re
import unicodedata
from difflib import SequenceMatcher
from typing import List, Optional

_VIDEO = re.compile(r'\b(x26[45]|h ?26[45]|hevc|xvid|dvdrip|bdrip|web ?rip|1080[pi]|2160p|720p|480p|dvd|mvid|epub|pdf|stems)\b')
# Words that may follow the album title without making it another album.
_QUALIFIERS = set('ltd limited deluxe edition expanded remaster remastered reissue anniversary special bonus tracks track '
                  'explicit clean version us uk eu jp japan advance promo retail digipak cd lp ep album web vinyl cdr '
                  'flac mp3 m4a aac alac wav 24bit 16bit 24 16 bit khz hi res hires lossless v0 320 320kbps 256 kbps cbr vbr bd '
                  'sacd digital download proper repack reissued the of and complete full single cdrip cds cdm album rar par2 sfv nzb yenc '
                  'lyrics included retail mp3s'.split())
_MARK = re.compile(r'^((19|20)\d\d|\d?cd|\d?lp|web|flac|mp3|24bit|16bit|vinyl|v0|320|320kbps|m4a|alac)$')


# Titles that are only a symbol, as releases spell them.
_SYMBOLS = {'÷': 'divide', '×': 'x', '+': 'plus', '=': 'equals', '-': 'subtract'}


def normalize(text: str) -> List[str]:
    text = _SYMBOLS.get((text or '').strip(), text)
    t = re.sub('â€[“”™˜]?|Â', ' ', text or '')  # a dash or quote in the wrong encoding
    t = unicodedata.normalize('NFKD', t)
    t = ''.join(c for c in t if not unicodedata.combining(c)).lower()
    t = re.sub(r"['’`´]", '', t).replace('&', ' and ').replace('λ', ' ')  # "Axwell Λ Ingrosso" is "Axwell /\ Ingrosso"
    return re.sub(r'[\W_]+', ' ', t).split()


# Words that only join: "Zombie x O Fortuna" = "Zombie vs O Fortuna", "Axwell & Ingrosso" = "Axwell Ingrosso".
CONNECTORS = {'x', 'vs', 'versus', 'and'}
GUEST_WORDS = {'feat', 'ft', 'featuring', 'with'}
# Parts of a title nobody files under: "(feat. X)", "(from DreamWorks Animation's "TROLLS")", "(Mixed)", "[Explicit]".
_NOISE = re.compile(r'\s*[\(\[][^)\]]*\b(feat|ft|featuring|with|from|explicit|clean|mixed|official|remaster(ed)?)\b[^)\]]*[\)\]]', re.I)


def song_words(title: str) -> List[str]:
    """The words a release or file of this song is named with: guests and notes dropped, joining words dropped, a
    remix's name kept ("Water Verve (Mixed) - DJ Quicksilver Remix" -> water verve dj quicksilver remix)."""
    t = _NOISE.sub('', title or '')
    t = re.sub(r'\s+(feat\.?|ft\.?|featuring)\s.*$', '', t, flags=re.I)
    return [w for w in normalize(t) if w not in CONNECTORS and w not in GUEST_WORDS] or normalize(title)


def _joined(words: List[str]) -> List[str]:
    """One spelling for the joining words a title can use: "Zombie vs O Fortuna" = "Zombie x O Fortuna"."""
    return ['x' if w in ('vs', 'versus') else w for w in words]


def query_text(text: str) -> str:
    """Search words for an indexer: like normalize, but "Can't" stays "can't" (indexers find "cant" in neither form)."""
    t = unicodedata.normalize('NFKD', (text or '').replace('’', "'").replace('&', ' and '))
    t = ''.join(c for c in t if not unicodedata.combining(c)).lower()
    return ' '.join(re.sub(r"[^\w']+|(?<!\w)'|'(?!\w)", ' ', t).split())


def _find(hay: List[str], needle: List[str], start: int = 0) -> int:
    for i in range(start, len(hay) - len(needle) + 1):
        if hay[i:i + len(needle)] == needle:
            return i
    return -1


_GLUE = {'and', 'x', 'vs', 'i'}  # "Axwell /\\ Ingrosso" is "Axwell and Ingrosso", "Axwell I Ingrosso", "Axwell Λ Ingrosso"


def _find_artist(hay: List[str], artist: List[str]) -> tuple:
    """(start, end) of the artist's words in hay, a joining word allowed between two of them; (-1, -1) when absent."""
    at = _find(hay, artist)
    if at >= 0:
        return at, at + len(artist)
    for i in range(len(hay)):
        k, j = i, 0
        while j < len(artist) and k < len(hay):
            if hay[k] == artist[j]:
                j, k = j + 1, k + 1
            elif j and hay[k] in _GLUE:
                k += 1
            else:
                break
        if j == len(artist) and len(artist) > 1:
            return i, k
    return -1, -1


_JOIN = {'feat', 'ft', 'featuring', 'and', 'with', 'x', 'vs'}


def primary_artist(credit: str) -> str:
    """The first artist of a credit: "Marshmello feat. Khalid" -> "Marshmello", "Fat Joe, Remy Ma, JAY Z featuring
    French Montana" -> "Fat Joe". "Simon & Garfunkel" stays: "&" joins duos as often as guests."""
    first = re.split(r'\s*(?:,|;|\s(?:feat\.?|ft\.?|featuring|with|vs\.?|x)\s)\s*', credit or '', maxsplit=1, flags=re.I)[0]
    return first.strip() or (credit or '')


def matches(release: str, artist: str, album: str, credit: str = '') -> bool:
    """credit: the song's full artist credit, when artist is only its first artist; its other names may stand
    between the artist and the title ("Marshmello Khalid-Silence")."""
    # RuTracker: "(Thrash Metal) [16/44] [WEB] Artist - Album - 2008, FLAC". Only when the artist is named after it.
    rest = re.sub(r'^(\s*(\([^)]*\)|\[[^\]]*\]))+\s*(?=\S)', '', release or '')
    if _find(normalize(rest), normalize(artist)) >= 0:
        release = rest
    words, a, b = _joined(normalize(release)), _joined(normalize(artist)), _joined(normalize(_NOISE.sub('', album or '')))
    if not a or not b or _VIDEO.search(' '.join(words)):
        return False
    if a[0] == 'the' and len(a) > 1 and _find_artist(words, a)[0] < 0:
        a = a[1:]
    at, i = _find_artist(words, a)
    if at < 0 or at > 3:  # "[01/12] Artist - Album" at most
        return False
    if words[i:i + len(a)] == a and words[i:i + len(b)] != b:
        i += len(a)  # "Artist - Artist - Album"
    if words[i:i + 1] and words[i] in _JOIN and words[i:i + len(b)] != b:
        i = next((k for k in range(i + 1, min(i + 8, len(words))) if words[k:k + len(b)] == b), i)  # "Artist & Other - Song"
    guests = set(normalize(credit)) - set(a) - {'the'}
    if guests and words[i:i + len(b)] != b:  # "Marshmello Khalid - Silence": the credit's other names
        k = i
        while k < min(i + 8, len(words)) and words[k:k + len(b)] != b and (words[k] in guests or words[k] in _JOIN):
            k += 1
        if words[k:k + len(b)] == b:
            i = k
    while i < len(words) and re.fullmatch(r'(19|20)\d\d', words[i]) and words[i:i + len(b)] != b:
        i += 1  # "Artist - 2008 - Album"
    if words[i:i + len(b)] != b:
        return False
    catalog = False
    for w in words[i + len(b):]:  # "Ghosts V" is not "Ghosts"
        if _MARK.match(w) or w in GUEST_WORDS:  # "Song (feat. X) - Single-FLAC", "Home with X Ambassadors": guests follow
            return True
        # "756792112-2", "B01N308TZ9"
        catalog = catalog or bool(re.fullmatch(r'\d{5,}|(?=.*\d.*\d)(?=.*[a-z])[a-z0-9]{8,}', w))
        if catalog and not w.isdigit() and re.search(r'\d', w):
            continue
        if w not in _QUALIFIERS and not (catalog and w.isdigit()) and not re.fullmatch(r'part\d*', w):
            return False
    return True


def quality(release: str) -> str:
    w = ' '.join(normalize(release))
    if re.search(r'\b(flac|alac|lossless)\b', w):
        return 'hires' if re.search(r'\b24 ?bit|\b24 ?(44|48|88|96|176|192)|\b2496\b', w) else 'flac'
    return 'mp3'


_TAG_WORD = re.compile(r'(19|20)\d\d|v\d|vbr\d?|\d{2,4}k(bps)?|\d{2}bit|\d{2,3}khz|\d{1,3}')


def _tags(name: str) -> str:
    """A file name without bracketed groups that only name the format or year: "Silence [VBR0]",
    "Song [320]", "Song (Explicit)", "Song [Single 2012]". "(Live)" and "(Remix)" stay."""
    def drop(m):
        words = normalize(m.group(1))
        return '' if words and all(w in _QUALIFIERS or _TAG_WORD.fullmatch(w) for w in words) else m.group(0)
    return re.sub(r'\s*[\(\[]([^)\]]*)[\)\]]', drop, name).strip() or name


def _stem(path: str) -> str:
    name = re.sub(r'\.\w+$', '', path.replace('\\', '/').rsplit('/', 1)[-1])
    return _tags(re.sub(r'-other$', '', name))  # the mounts mark a release's small files that way


def _best_format(files: List[str], hits: List[int]) -> List[int]:
    """The same song as FLAC and MP3: the FLAC."""
    flac = [i for i in hits if files[i].lower().endswith('.flac')]
    return flac if flac and len(flac) < len(hits) else hits


def pick_songs(files: List[str], tracks: List[dict], titles: List[str]) -> dict:
    """{title: file} for the titles whose file can be told apart."""
    out, files = {}, sorted(files)
    names = [normalize(_stem(f)) for f in files]
    exact = pick_exact(files, [{'title': t} for t in titles], '')
    for title in titles:
        if title in exact:  # "Far Away", not "Far Away (Live)"
            out[title] = exact[title]
            continue
        want = normalize(title)
        ends = [i for i, n in enumerate(names) if want and n[-len(want):] == want]
        hits = ends or [i for i, n in enumerate(names) if want and _find(n, want) >= 0]
        if len(hits) != 1:
            at = [i for i, t in enumerate(tracks) if t['title'] == title]
            if len(files) != len(tracks) or len(at) != 1:
                continue
            hits = at  # same track count: go by position
        out[title] = files[hits[0]]
    return out


def song_files(paths: List[str], artist: str, title: str, most: int = 5) -> List[str]:
    """The files of a big pack that can be this song, FLAC first. Each is judged by its own name (and, in a pack of
    several artists, must name the artist there or in its folders); tags and length decide between them later."""
    who, out = normalize(artist), []
    guests = re.compile(r'^(\W*' + r'\W+'.join(map(re.escape, who)) + r')\s*(&|,|\b(and|x|with|vs)\b)[^-]*\s-\s', re.I) if who else None
    for p in paths:
        folder, _, name = p.replace('\\', '/').rpartition('/')
        # "Artist & Guest - Song": the guest is not part of the song's name
        bare_name = guests.sub(r'\1 - ', name.replace('_', ' ')) if guests else name
        if pick_exact([f'{folder}/{bare_name}'], [{'title': title, 'artist': artist}], '') and (
                _find(normalize(name.replace('_', ' ')), who) >= 0 or _find(normalize(folder.replace('_', ' ')), who) >= 0):
            out.append(p)
    return sorted(out, key=lambda p: not p.lower().endswith('.flac'))[:most]


_PACK = re.compile(r'\b(discography|complete|collection|anthology|greatest|best of|essential|hits|albums)\b', re.I)


def core(title: str) -> List[str]:
    """The song's own words: "Blue (Da Ba Dee) - Gabry Ponte Ice Pop Radio" -> blue. Which version it is, the length
    says later."""
    t = re.sub(r'\s*[\(\[][^)\]]*[\)\]]', '', (title or '').split(' - ')[0])
    return normalize(t) or normalize(title)


def holders(results: List[dict], artist: str, title: str) -> List[dict]:
    """Releases that are not this song's album but name the artist and the song: its single, a CD maxi with its
    remixes, a remix EP. The smallest first (a single before an album), FLAC before MP3 at the same size."""
    out, seen, want = [], set(), core(title)
    a = normalize(artist)
    for r in results:
        words = normalize(r.get('name') or '')
        key = f"{r.get('name')}|{round((r.get('bytes') or 0) / 1e6)}"
        at, end = _find_artist(words, a)
        if key in seen or not want or _VIDEO.search(' '.join(words)) or not 0 <= at <= 4 or _find(words[end:], want) < 0:
            continue
        seen.add(key)
        out.append({**r, 'quality': quality(r['name']), 'key': key})
    version = set(normalize(title)) - set(want) - set(a) - {'feat', 'ft', 'with', 'and', 'the'}

    def order(r):
        words = set(normalize(r['name']))
        other_mix = bool(words & {'remix', 'mix', 'edit', 'bootleg', 'rework'}) and not words & version
        return (-len(words & version), other_mix, round((r.get('bytes') or 0) / 50e6), r['quality'] == 'mp3')
    return sorted(out, key=order)


def packs(results: List[dict], artist: str, charts: str = '') -> List[dict]:
    """Releases that may hold a song of this artist, the fullest first. charts: the year of chart packs, which name
    no artist; year-end packs first."""
    out, seen = [], set()
    for r in results:
        words, mb = normalize(r['name']), (r.get('bytes') or 0) / 1e6
        key = f"{r['name']}|{round(mb)}"
        link = re.search(r'btih:([0-9a-zA-Z]+)', r.get('magnet') or '')
        one = link.group(1).lower() if link else key
        at = 0 if charts else _find(words, normalize(artist))
        if one in seen or _VIDEO.search(' '.join(words)) or not 0 <= at <= 4 or charts and ('japan' in words or charts not in words):
            continue
        seen.add(one)
        out.append({**r, 'quality': quality(r['name']), 'key': key, 'hash': link.group(1).lower() if link else ''})
    first = re.compile(r'year.?end', re.I) if charts else _PACK
    return sorted(out, key=lambda r: (not first.search(r['name']), -(r.get('bytes') or 0)))


def obfuscated(path: str) -> bool:
    """A hash for a name: "26898700d3fd90d03b639b9682ab55af.flac", "HqifhbykXeoPfbfQ12yydNF0ulkU.mp3"."""
    base = re.sub(r'\.\w+$', '', path.replace('\\', '/').rsplit('/', 1)[-1])
    return bool(re.fullmatch(r'[0-9a-f]{16,}', base, re.I) or (
        re.fullmatch(r'[A-Za-z0-9]{20,}', base) and re.search(r'\d', base) and re.search(r'[a-z]', base) and re.search(r'[A-Z]', base)))


def pick_tagged(probed: List[dict], songs: List[dict]) -> dict:
    """{title: file} by what the files say about themselves: probed is [{'file', 'title', 'ms'}] from their tags.
    The length tells versions apart: a song of a known length is never matched to one 15 seconds off."""
    out = {}
    for s in songs:
        ms = s.get('ms') or 0

        def off(p):
            return abs(p['ms'] - ms) if ms and p['ms'] else 0
        hits = [p for p in probed if p['title'] and normalize(plain(p['title'])) == normalize(plain(s['title'])) and off(p) <= 15000]
        if not hits and ms:  # "Song - Radio Edit" is the album's "Song" when it is just as long
            hits = [p for p in probed if p['title'] and p['ms'] and bare(p['title']) == bare(s['title']) and off(p) <= 3000]
        if not hits and ms:  # "Ooh Aah" is "Ooh Ahh (My Life Be Like)" when the length agrees too
            want = ' '.join(bare(s['title']))
            hits = [p for p in probed if p['title'] and p['ms'] and off(p) <= 3000 and len(want) > 4
                    and SequenceMatcher(None, ' '.join(bare(p['title'])), want).ratio() >= 0.8]
        if len(hits) > 1:
            best = _best_format([p['file'] for p in hits], list(range(len(hits))))
            hits = sorted((hits[i] for i in best), key=off)
            if len(hits) > 1 and (not ms or off(hits[0]) == off(hits[1])):  # one FLAC among MP3s is the pick
                hits = hits[:1] if len({p['ms'] // 2000 for p in hits}) == 1 else []
        if not hits and ms:  # an obfuscated, untagged file: only its length can say, and only when one file has it
            near = [p for p in probed if not p['title'] and p['ms'] and obfuscated(p['file']) and off(p) <= 2000]
            hits = near if len(near) == 1 and not any(abs(p['ms'] - near[0]['ms']) <= 4000 for p in probed if p is not near[0]) else []
        if hits:
            out[s['title']] = hits[0]['file']
    return out


def bare(title: str) -> List[str]:
    """Title words without "(feat. X)", "- Remastered 2011", "[Deluxe]"..."""
    t = re.sub(r'\s*[\(\[][^)\]]*[\)\]]', '', title or '')
    t = re.sub(r'\s+-\s+[^-]*\b(remaster(ed)?|mix|version|edit|mono|stereo|live|deluxe|single|ep)\b.*$', '', t, flags=re.I)
    return normalize(t) or normalize(title)


_SAME = re.compile(r'\b(feat|ft|featuring|with|remaster(ed)?|explicit|clean|mono|stereo|album version|single version|'
                   r'original mix|deluxe|bonus|expanded|anniversary|edition)\b', re.I)
# Never "the same" even beside such words: "(Re-Recorded - 2024 Remaster)" is another recording.
_OTHER = re.compile(r'\b(re-?record(ed|ing)?|live|remix|acoustic|instrumental|karaoke|demo|cover|sped up|slowed)\b', re.I)


def plain(title: str, file_name: bool = False) -> str:
    """The title without additions that do not make it another recording or album: "(feat. X)",
    "- 2017 Remaster", "(Deluxe Edition)", "- EP". "(Live)" and "(X Remix)" stay."""
    t = re.sub(r'\s*[\(\[]([^)\]]*)[\)\]]', lambda m: '' if _SAME.search(m.group(1)) and not _OTHER.search(m.group(1))
               else m.group(0), title or '')
    # After a dash: in a file name the last part is usually the song itself ("Artist - Song ft X").
    same = re.compile(r'^\s*((\d{4}\s+)?(digital(ly)?\s+)?remaster(ed)?\b)' if file_name else
                      r'^\s*(feat|ft|featuring|with)\b|^(?!.*\b(feat|ft|with)\b).*' + _SAME.pattern, re.I)
    t = re.sub(r'\s+-\s+([^-]*)$', lambda m: '' if same.search(m.group(1)) or m.group(1).strip().lower() in ('ep', 'single')
               else m.group(0), t)
    return t.strip() or (title or '')


_EDIT = re.compile(r'^(.*?)\s*(?:-\s*|[\(\[]\s*)(radio edit|radio mix|radio version|single version|single edit|edit|'
                   r'short version|7" version|clean edit)\s*[\)\]]?\s*$', re.I)


def edit_base(title: str) -> str:
    """The title without an edit's mark ("Freaks - Radio Edit" -> "Freaks"); '' when it is not an edit."""
    m = _EDIT.match(title or '')
    return m.group(1).strip() if m and m.group(1).strip() else ''


def pick_exact(files: List[str], songs: List[dict], context: str) -> dict:
    """pick_songs without a catalog track list (a Spotify import). A file is a song only when the rest of its
    name is numbers, the artist or album (context), or words every file has: "Go" is not "Here We Go"."""
    files = sorted(files)
    names = []
    for f in files:
        # "Song feat. X" loses the guest; "Artist feat. X - Song" loses the part up to the dash instead.
        stem = re.sub(r'^(.*?)\b(feat|ft|featuring)\b\.?[^-]*\s-\s', r'\1 - ', _stem(f).replace('_', ' '), flags=re.I)
        n = normalize(plain(stem, file_name=True))
        cut = next((k for k, w in enumerate(n) if k and w in ('feat', 'ft', 'featuring')), len(n))
        names.append(n[:cut])
    shared = set.intersection(*map(set, names)) if len(names) > 2 else set()
    out = {}
    for s in songs:
        # Joining and guest words too: "Mark Van Dale & Enrico - Water Verve", "..._with_enrico-water_verve" (context
        # holds every credited artist).
        noise = set(normalize(f"{context} {s.get('artist') or ''}")) | shared | {'track'} | CONNECTORS | GUEST_WORDS

        def is_noise(words):
            return all(w.isdigit() or w in noise for w in words)
        hits = []
        # Then the words a file of it is named with (song_words): "Water Verve (Mixed) - DJ Quicksilver Remix" is
        # filed as "Water Verve (DJ Quicksilver remix)".
        for want in dict.fromkeys(map(tuple, (normalize(s['title']), normalize(plain(s['title'])), song_words(s['title'])))):
            want = list(want)
            hits = [i for i, n in enumerate(names) if want and any(
                n[k:k + len(want)] == want and is_noise(n[:k]) and is_noise(n[k + len(want):])
                for k in range(len(n) - len(want) + 1))]
            if hits:
                break
        if not hits and s.get('n'):  # "05.flac", "Track 05.flac": the name says nothing else
            numbers = [next((w.lstrip('0') for w in n if w.isdigit()), '') for n in names]
            want = (str(s['n']), f"{s.get('disc') or 1}{int(s['n']):02d}")
            hits = [i for i, x in enumerate(numbers) if x in want] if all(is_noise(n) for n in names) else []
        hits = _best_format(files, hits)
        if len(hits) == 1:
            out[s['title']] = files[hits[0]]
    return out


def song_on(tracks: List[dict], title: str) -> str:
    """The catalog's title for a song, '' when it is not on the track list."""
    for want in (normalize, lambda t: normalize(plain(t))):
        hits = [t['title'] for t in tracks if want(t['title']) == want(title)]
        if hits:
            return hits[0]
    return ''


_ORDER = {'flac': ('flac', 'hires', 'mp3'), 'hires': ('hires', 'flac', 'mp3'), 'mp3': ('mp3', 'flac', 'hires')}
_MIN_MB_PER_TRACK = {'flac': 6, 'hires': 12, 'mp3': 1.5}


def rank(results: List[dict], artist: str, album: str, tracks: int = 0, prefer: str = 'flac',
         tried: Optional[list] = None, credit: str = '') -> List[dict]:
    """Matching releases, best first. Incomplete posts (too small for the track count) are left out."""
    order, out, seen = _ORDER.get(prefer, _ORDER['flac']), [], set(tried or [])
    for r in results:
        name, mb = r.get('name') or '', (r.get('bytes') or 0) / 1e6
        q = quality(name)
        key = f'{name}|{round(mb)}'
        if key in seen or not matches(name, artist, album, credit) or (mb and mb < _MIN_MB_PER_TRACK[q] * max(1, tracks) * 0.5):
            continue
        seen.add(key)
        out.append({**r, 'quality': q, 'key': key})
    return sorted(out, key=lambda r: order.index(r['quality']))
