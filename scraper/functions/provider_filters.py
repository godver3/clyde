"""Version filters scoped to one debrid provider ('debrid:<provider>').

A filter's source is 'both', 'nzb', 'debrid' (every debrid provider) or
'debrid:<key>' for one provider, e.g. 'debrid:realdebrid'. Provider-scoped
filters can't decide at scrape time (the provider is picked later, by cache
check), so a matching Filter Out — or a Filter In that doesn't match — puts that
provider on the result's ``blocked_providers`` list instead of rejecting it. The
cache check and add then skip blocked providers. A result is rejected only when
every provider that takes new releases is blocked for it.
"""
from typing import Any, Callable, Dict, Iterable, List, Optional, Set

from utilities.settings import get_setting

PREFIX = 'debrid:'

# Settings / PROVIDER_NAME spellings -> one key
DISPLAY_NAMES = {
    'realdebrid': 'Real-Debrid', 'alldebrid': 'AllDebrid', 'premiumize': 'Premiumize',
    'torbox': 'Torbox', 'debridlink': 'Debrid-Link', 'highway': 'HighWay',
}


def provider_key(name: Optional[str]) -> str:
    """'RealDebrid' / 'Real-Debrid' / 'realdebrid' -> 'realdebrid'."""
    return str(name or '').strip().lower().replace('-', '').replace(' ', '')


def scoped_provider(source: Optional[str]) -> Optional[str]:
    """The provider key of a 'debrid:<key>' source, else None."""
    source = str(source or '')
    return provider_key(source[len(PREFIX):]) if source.startswith(PREFIX) else None


def configured_providers() -> List[Dict[str, Any]]:
    """Configured debrid providers in order: [{'key', 'name', 'adds'}].

    'adds' is False for a streaming-only fallback, which never receives new
    releases. The flag only counts with the built-in mount (as in
    debrid.get_debrid_providers); with cli_mount/Zurg such a fallback still adds.
    """
    try:
        from debrid import _stream_only_allowed
        stream_only_on = bool(_stream_only_allowed())
    except Exception:
        stream_only_on = False
    out, seen = [], set()
    primary = get_setting('Debrid Provider', 'provider', '') or ''
    entries = [(primary, False)] if primary and str(primary).lower() not in ('none', '') else []
    for fb in get_setting('Debrid Provider', 'fallback_providers', []) or []:
        if isinstance(fb, dict) and fb.get('provider') and fb.get('api_key'):
            entries.append((fb['provider'], bool(fb.get('stream_only')) and stream_only_on))
    for name, stream_only in entries:
        key = provider_key(name)
        if key and key not in seen:
            seen.add(key)
            out.append({'key': key, 'name': DISPLAY_NAMES.get(key, str(name)), 'adds': not stream_only})
    return out


def adding_provider_keys() -> List[str]:
    return [p['key'] for p in configured_providers() if p['adds']]


def blocked_providers(filter_in: Iterable[Dict[str, str]], filter_out: Iterable[Dict[str, str]],
                      matches: Callable[[str], bool]) -> Set[str]:
    """Providers this result must not go to.

    ``filter_in`` / ``filter_out`` are normalised {'pattern', 'source'} dicts;
    ``matches(pattern)`` says whether the result matches a pattern. Only
    provider-scoped entries are looked at; 'both' / 'debrid' ones are applied
    by the caller as before.
    """
    blocked: Set[str] = set()
    scoped_in: Dict[str, List[str]] = {}
    for p in filter_in:
        key = scoped_provider(p.get('source'))
        if key and p.get('pattern'):
            scoped_in.setdefault(key, []).append(p['pattern'])
    for key, patterns in scoped_in.items():
        if not any(matches(pat) for pat in patterns):
            blocked.add(key)
    for p in filter_out:
        key = scoped_provider(p.get('source'))
        if key and key not in blocked and p.get('pattern') and matches(p['pattern']):
            blocked.add(key)
    return blocked


def allowed(provider_name: str, blocked: Optional[Iterable[str]]) -> bool:
    return provider_key(provider_name) not in set(blocked or ())
