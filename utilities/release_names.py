"""Telling whether two names refer to the same release.

One release is listed under a different link by every indexer and tracker, so a
replacement that should skip "this release" has to go by its name. cli_mount also
renames its jobs "Title (Year) - {imdb-...} - version - (release tail)", so a row's
stored title can be that job name rather than the release name itself.
"""

import re

_VIDEO_EXT = re.compile(r'\.(mkv|mp4|avi|m4v|ts|wmv|nzb)$', re.IGNORECASE)
_JOB_TAIL = re.compile(r'\(([^()]+)\)\s*$')


def release_key(name: str) -> str:
    """A release name reduced to its letters and digits, without the file extension."""
    return re.sub(r'[^a-z0-9]', '', _VIDEO_EXT.sub('', (name or '').strip()).lower())


def same_release(name: str, candidate: str) -> bool:
    """True if `candidate` is the release `name` refers to: the same name, or for a
    cli_mount job name a release title ending in the job's "(release tail)"."""
    cand = release_key(candidate)
    if not cand:
        return False
    if cand == release_key(name):
        return True
    for a, b in ((name, cand), (candidate, release_key(name))):
        m = _JOB_TAIL.search(a or '')
        tail = release_key(m.group(1)) if m else ''
        if len(tail) >= 12 and b.endswith(tail):
            return True
    return False


def any_same_release(names, candidates) -> bool:
    return any(same_release(n, c) for n in names or [] if n for c in candidates or [] if c)
