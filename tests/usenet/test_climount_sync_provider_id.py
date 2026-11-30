"""cli_mount sync must store the torrent id on Clyde's own debrid.

cli_mount's provider_id is the id on its *active* debrid. A user migrating
from Real-Debrid to Debrid-Link keeps both in cli_mount but only Debrid-Link
in Clyde; storing the Real-Debrid id broke every later Debrid-Link lookup.
"""
from usenet.climount_sync import _build_update, _pick_provider_id

BOTH = {
    'protocol': 'torrent',
    'provider_id': 'RDID',
    'providers': [
        {'type': 'realdebrid', 'name': 'RealDebrid', 'id': 'RDID', 'active': True},
        {'type': 'debridlink', 'name': 'Debrid-link', 'id': 'dl-1', 'active': False},
    ],
}


def _torrent_id(sets, params):
    for i, s in enumerate(sets):
        if s.startswith('filled_by_torrent_id'):
            return params[i]
    return None


def test_uses_own_debrid_id_over_active():
    assert _pick_provider_id(BOTH, {'debridlink'}) == 'dl-1'
    sets, params = _build_update(BOTH, {}, own_types={'debridlink'})
    assert _torrent_id(sets, params) == 'dl-1'


def test_prefers_active_when_clyde_uses_both():
    assert _pick_provider_id(BOTH, {'debridlink', 'realdebrid'}) == 'RDID'


def test_leaves_id_alone_when_not_on_own_debrid():
    entry = dict(BOTH, providers=[BOTH['providers'][0]])
    assert _pick_provider_id(entry, {'debridlink'}) == ''
    sets, params = _build_update(entry, {}, own_types={'debridlink'})
    assert _torrent_id(sets, params) is None


def test_legacy_cli_mount_without_providers():
    entry = {'protocol': 'torrent', 'provider_id': 'RDID'}
    assert _pick_provider_id(entry, {'debridlink'}) == 'RDID'


def test_unknown_own_providers_keeps_legacy():
    assert _pick_provider_id(BOTH, set()) == 'RDID'


def test_nzb_untouched():
    entry = {'protocol': 'nzb', 'provider_id': 'nzb:abc', 'providers': []}
    assert _pick_provider_id(entry, {'debridlink'}) == 'nzb:abc'
