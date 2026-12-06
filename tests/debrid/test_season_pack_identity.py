#!/usr/bin/env python3
"""Tests for the shared season-pack/episode identity helper (godver3/cli_debrid#496 item 2).

Several reuse paths classified a sibling as a season pack using only one or
two of filled_by_file, filled_by_title, and original_scraped_torrent_title,
with a narrow [Ss]\\d{2}[Ee]\\d{2} pattern that misses 1-digit seasons and
3-digit episode numbers. debrid/common/utils.py's is_likely_season_pack /
release_identity_has_episode_marker replace that with one helper checking
every available identity field and a broader [Ss]\\d{1,2}[Ee]\\d{1,3} pattern.

queues/scraping_queue.py, queues/torrent_processor.py and queues/run_program.py
can't be imported in this test environment (bencodepy / plexapi missing, same
constraint as the rest of this suite), so their wiring is asserted against
source text instead.
"""

import importlib.util
import unittest
from pathlib import Path
from tests._source import runner_source, runner_method, runner_tree  # noqa: F401

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _load_utils():
    spec = importlib.util.spec_from_file_location('_debrid_common_utils_under_test',
                                                    PROJECT_ROOT / 'debrid' / 'common' / 'utils.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


utils = _load_utils()


class TestReleaseIdentityHasEpisodeMarker(unittest.TestCase):
    def test_detects_marker_in_any_field(self):
        self.assertTrue(utils.release_identity_has_episode_marker('Show.S03.WEB-DL', 'Show.S03E01.mkv'))
        self.assertTrue(utils.release_identity_has_episode_marker(None, None, 'Show.S03E01.mkv'))

    def test_no_marker_when_absent_everywhere(self):
        self.assertFalse(utils.release_identity_has_episode_marker('Show.S03.WEB-DL', 'abc123.mkv'))

    def test_one_digit_season_detected(self):
        # The old [Ss]\d{2}[Ee]\d{2} pattern missed this.
        self.assertTrue(utils.release_identity_has_episode_marker('Show.S1E1.WEB-DL'))

    def test_three_digit_episode_detected(self):
        # Long-running anime, e.g. S01E101 — the old pattern capped at 2 digits.
        self.assertTrue(utils.release_identity_has_episode_marker('Show.S01E101.WEB-DL'))

    def test_detects_separated_and_ep_prefixed_markers(self):
        # "Lost S01 EP01 ..." was read as a season pack and all of S01 coalesced onto it.
        self.assertTrue(utils.release_identity_has_episode_marker('Lost S01 EP01 1080p BluRay DTS x264-CtrlHD'))
        self.assertTrue(utils.release_identity_has_episode_marker('Show.S01.E01.1080p'))
        self.assertTrue(utils.release_identity_has_episode_marker('Show S01 E01 1080p'))
        self.assertTrue(utils.release_identity_has_episode_marker('Show.S01-E12.720p'))
        self.assertFalse(utils.is_likely_season_pack('Lost S01 EP01 1080p BluRay DTS x264-CtrlHD'))

    def test_season_pack_tags_are_not_episode_markers(self):
        for title in ('Show S01 ENG 1080p', 'Show.S01.EAC3.1080p', 'Show S01 Extras 1080p',
                      'Show.S01.1080p.WEB-DL', 'Lost S01-S06 Complete 1080p'):
            self.assertFalse(utils.release_identity_has_episode_marker(title), title)
            self.assertTrue(utils.is_likely_season_pack(title), title)


class TestEpisodeNumbersWithoutSxxExx(unittest.TestCase):
    """godver3/clyde#639: "[DB]Saiki Kusuo no Psi-nan - 01 (...)" has no SxxExx,
    so it counted as a season pack and the NZB health check pulled all 23
    Wanted siblings onto episode 1's job."""

    SINGLES = (
        '[DB]Saiki Kusuo no Psi-nan - 01 (Dual Audio 10bit BD1080p x265)',
        '[DB]Saiki Kusuo no Psi-nan - 03 (Dual Audio 10bit BD1080p x265).mkv',
        '[SubsPlease] One Piece - 1100 (1080p) [ABCD1234]',
        'The.Disastrous.Life.Of.Saiki.K.E02.1080p.BluRay.x264-URANiME',
        'Kimetsu no Yaiba - Ep 05',
        '[Group] Show Title 2 - 05 [1080p]',
        '/mnt/nzb/[DB]Show - 07 (BD1080p)/[DB]Show - 07 (BD1080p).mkv',
        '[Group] Show - 04 REPACK2 [1080p]',
        '[Group] Show - 05 Part 2 [1080p]',
    )
    PACKS = (
        '[DB]Saiki Kusuo no Psi-nan (Season 1) (Dual Audio 10bit BD1080p x265)',
        '[DB]Saiki Kusuo no Psi-nan - 01-24 (BD1080p)',
        '[Erai-raws] Mob Psycho 100 III - 01-12 [1080p]',
        'Spy x Family Season 2 [01-12]',
        'Mob Psycho 100 (Season 2) [Batch]',
        '86 Eighty-Six (Season 1) [1080p]',
        '9-1-1.S04.1080p',
        '24 Season 3 Complete 720p',
        # PTT reads REPACK2 / "Part 2" as episode 2 on its own.
        'Show.S01.REPACK2.1080p.WEB-DL',
        'Show.S01.PROPER2.1080p',
        'Bleach Thousand-Year Blood War Part 2 1080p',
        'Mushoku Tensei S02 Part 1 + 2 1080p',
    )

    def test_single_episodes_are_not_packs(self):
        for title in self.SINGLES:
            self.assertTrue(utils.release_identity_has_episode_marker(title), title)
            self.assertFalse(utils.is_likely_season_pack(title, ''), title)

    def test_batches_and_season_packs_stay_packs(self):
        for title in self.PACKS:
            self.assertTrue(utils.is_likely_season_pack(title), title)

    def test_issue_639_pull_decision(self):
        # usenet_tasks health check: _is_pack_fn(nzb_title, filled_by_title)
        title = '[DB]Saiki Kusuo no Psi-nan - 01 (Dual Audio 10bit BD1080p x265)'
        self.assertFalse(utils.is_likely_season_pack(title, title))

class TestIsLikelySeasonPack(unittest.TestCase):
    def test_pack_title_with_no_episode_marker(self):
        self.assertTrue(utils.is_likely_season_pack('Show.S03.WEB-DL', ''))

    def test_episode_marker_in_filename_blocks_pack_classification(self):
        # The exact regression this issue described: an obfuscated/season-level
        # title with the real episode marker only in the downloaded filename.
        self.assertFalse(utils.is_likely_season_pack('Show.S03.REPACK.WEB-DL', 'Show.S03E01.mkv'))

    def test_episode_marker_only_in_filled_by_title_blocks_pack_classification(self):
        # A provider can obfuscate the filename while filled_by_title (the
        # structured job title cli_debrid built) still carries the marker —
        # checking only title+filename (as every fixed call site used to)
        # missed this.
        self.assertFalse(utils.is_likely_season_pack('abc123.mkv', '', 'Show - S03E01 - Title'))

    def test_all_fields_empty_is_never_a_pack(self):
        # An unresolved sibling (fields not written back yet) must not be
        # mistaken for pack evidence — several call sites' comments describe
        # this exact wrong-job-reuse bug when the default was flipped.
        self.assertFalse(utils.is_likely_season_pack('', '', ''))
        self.assertFalse(utils.is_likely_season_pack())


class TestCallSiteWiring(unittest.TestCase):
    def _source(self, relpath):
        return (PROJECT_ROOT / relpath).read_text()

    def test_scraping_queue_uses_shared_helper_with_all_three_fields(self):
        src = self._source('queues/scraping_queue.py')
        self.assertIn('from debrid.common import is_likely_season_pack', src)
        self.assertIn('is_likely_season_pack(_coal_title, _coal_file, _coal_job_title)', src)
        self.assertNotIn(r"[Ss]\d{2}[Ee]\d{2}", src)

    def test_torrent_processor_uses_shared_helper_everywhere(self):
        src = self._source('queues/torrent_processor.py')
        self.assertEqual(src.count('from debrid.common import is_likely_season_pack'), 3)
        self.assertIn('filled_by_title: str = ', src)
        self.assertNotIn(r"[Ss]\d{2}[Ee]\d{2}", src)

    def test_run_program_uses_shared_helper_at_every_stale_check(self):
        src = runner_source()
        self.assertEqual(src.count('from debrid.common import is_likely_season_pack'), 5)
        self.assertNotIn(r"[Ss]\d{2}[Ee]\d{2}", src)

    def test_debrid_common_exports_the_helper(self):
        src = self._source('debrid/common/__init__.py')
        self.assertIn('is_likely_season_pack', src)
        self.assertIn('release_identity_has_episode_marker', src)


if __name__ == '__main__':
    unittest.main()
