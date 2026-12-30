"""A complete-series pack holds every episode, whatever number is asked for.

Its episode list is only filled in as 1..largest season count. Death Note in
its story-arc order (seasons of 26 and 11) translates arc S02E03 to aired
S01E29, and "does [1..26] contain 29?" rejected every complete pack.
"""
import database  # noqa: F401  (app import order)
from scraper.functions.file_processing import _process_single_title
from scraper.functions.filter_results import filter_results

VERSION = {'similarity_threshold': 0.8, 'max_resolution': '1080p', 'resolution_wanted': '<=',
           'min_size_gb': 0, 'max_size_gb': float('inf')}


def _run(name, episode):
    result = {'title': name, 'original_title': name, 'size': 40.0, 'seeders': 10, 'source': 'Test',
              'magnet': 'magnet:?xt=urn:btih:' + 'a' * 40}
    result['parsed_info'] = _process_single_title((name, result['size']))
    kept, _ = filter_results([result], '1', 'Death Note', 2006, 'episode', 1, episode, False, VERSION, 24, 37,
                             {1: 26, 2: 11}, ['Animation', 'anime'])
    return bool(kept), result.get('filter_reason')


def test_complete_pack_kept_for_an_episode_past_the_largest_season():
    assert _run('[AnimeRG] Death Note Bluray The Complete Series [1080p] [Dual Audio]', 29)[0]


def test_numbered_batch_still_needs_the_episode():
    kept, reason = _run('[Redc4t] Death Note - 25-37 [BD 1080p] [Batch]', 3)
    assert not kept and 'does not contain episode 3' in reason
    assert _run('[Redc4t] Death Note - 25-37 [BD 1080p] [Batch]', 29)[0]
