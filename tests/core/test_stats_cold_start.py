"""Home page right after a restart: the stats placeholder keeps the cli_mount layout."""
from unittest import mock

import pytest

import database  # noqa: F401  (app import order)
from database import statistics as st


@pytest.fixture
def cold_cache():
    saved = dict(st.download_stats_cache)
    st.download_stats_cache.update(active_downloads=None, usage_stats=None, last_update=0, last_attempt=0)
    with mock.patch.object(st, '_run_stats_refresh'), mock.patch.object(st, '_STATS_COLD_START_WAIT', 0):
        yield
    st.download_stats_cache.clear()
    st.download_stats_cache.update(saved)


@pytest.mark.parametrize('mode, source', [('combined', 'combined'), ('usenet', 'climount')])
def test_placeholder_keeps_the_mount_source(cold_cache, mode, source):
    with mock.patch.object(st, 'resolve_stats_mode', return_value=mode):
        active, _ = st.get_cached_download_stats()
    assert active['status'] == 'loading'
    assert active['source'] == source
    # Never the debrid-only library_size_cache.json value
    assert active['library_size'] == '…'


def test_debrid_mode_placeholder_has_no_source(cold_cache):
    with mock.patch.object(st, 'resolve_stats_mode', return_value='debrid'):
        active, _ = st.get_cached_download_stats()
    assert 'source' not in active


DEBUG_STATS = {'usenet': {'pool': {'active': 1, 'idle': 2, 'max_connections': 10}},
               'repair': {'health': {'broken': 4}}, 'content': {'total_size': 1024}}


@pytest.fixture
def mount_mode(cold_cache):
    with mock.patch.object(st, 'resolve_stats_mode', return_value='combined'), \
            mock.patch('usenet.usenet_configured', return_value=True):
        yield


def test_mount_not_up_yet_keeps_the_layout_and_is_retried(mount_mode):
    """The mount starts after Clyde: its first refused call was cached for 5 minutes
    without a source, so Home lost the Broken pill and showed the debrid-only size."""
    with mock.patch.object(st, '_fetch_climount_debug_stats', return_value=None):
        st._refresh_download_stats_blocking()
    active = st.download_stats_cache['active_downloads']
    assert (active['source'], active['library_size'], active['broken_nzbs']) == ('combined', '…', None)
    assert st.download_stats_cache['last_update'] == 0  # not fresh: the next load retries


def test_mount_outage_keeps_the_last_good_stats(mount_mode):
    with mock.patch.object(st, '_fetch_climount_debug_stats', return_value=DEBUG_STATS), \
            mock.patch.object(st, '_fetch_climount_broken_split', return_value=(1, 3)):
        st._refresh_download_stats_blocking()
    good = dict(st.download_stats_cache['active_downloads'])
    assert (good['broken_nzbs'], good['broken_debrid']) == (1, 3)
    st.download_stats_cache['last_update'] = 0
    with mock.patch.object(st, '_fetch_climount_debug_stats', return_value=None):
        st._refresh_download_stats_blocking()
    assert st.download_stats_cache['active_downloads'] == good


def test_slow_broken_count_does_not_hold_back_the_other_stats(mount_mode):
    seen = {}

    def split(total):
        seen.update(st.download_stats_cache['active_downloads'])
        return 1, 3
    with mock.patch.object(st, '_fetch_climount_debug_stats', return_value=DEBUG_STATS), \
            mock.patch.object(st, '_fetch_climount_broken_split', side_effect=split):
        st._refresh_download_stats_blocking()
    assert seen['limit'] == 10 and seen['broken_nzbs'] is None  # published, count pending
    assert st.download_stats_cache['active_downloads']['broken_debrid'] == 3
