"""Raw dedup across scrapers (scraper.functions.deduplicate_results.deduplicate_results).

The same torrent often comes back from several scrapers. The kept copy used to
be whichever dict had the most keys, so lean scrapers (Comet, Torrentio,
AIOStreams) never won an overlap and their scraper priority was ignored.
"""
import unittest

from scraper.functions.common import version_scraper_priority
from scraper.functions.deduplicate_results import deduplicate_results

H = 'a' * 40


def res(source, *, seeders=None, info_hash=H, magnet=None, size=10.0,
        title='Movie.2020.1080p.WEB-DL', **extra):
    r = {
        'title': title, 'size': size, 'source': source, 'indexer': '',
        'magnet': magnet if magnet is not None else f'magnet:?xt=urn:btih:{info_hash}',
        'info_hash': info_hash, 'parsed_info': {},
    }
    if seeders is not None:
        r['seeders'] = seeders
    r.update(extra)
    return r


def prio(**scores):
    """Version settings giving these scrapers a per-version priority."""
    return {'enable_scraper_priorities': True, **scores}


class RawDedupTests(unittest.TestCase):
    def test_priority_beats_more_keys(self):
        comet = res('Comet_1')
        zilean = res('Zilean_1', audio='x', codec='y', hdr='z', year=2020, quality='q')
        [kept] = deduplicate_results([zilean, comet], prio(Comet_1=100))
        self.assertEqual(kept['source'], 'Comet_1')
        self.assertNotIn('codec', kept)  # only languages/additional_metadata/seeders merge

    def test_seeders_beat_more_keys_at_equal_priority(self):
        tio = res('Torrentio_1', seeders=50)
        jk = res('Jackett_1', seeders=3, torrent_url='http://j/1', magnet_link='m')
        [kept] = deduplicate_results([jk, tio])
        self.assertEqual(kept['source'], 'Torrentio_1')

    def test_more_keys_still_decides_without_priority_or_seeders(self):
        comet = res('Comet_1')
        zilean = res('Zilean_1', audio='x', codec='y')
        self.assertEqual(deduplicate_results([comet, zilean])[0]['source'], 'Zilean_1')
        self.assertEqual(deduplicate_results([zilean, comet])[0]['source'], 'Zilean_1')

    def test_full_tie_keeps_first(self):
        a, b = res('Comet_1'), res('Torrentio_1')
        self.assertEqual(deduplicate_results([a, b])[0]['source'], 'Comet_1')

    def test_per_version_priority_counts(self):
        comet = res('Comet_1 - tracker')
        zilean = res('Zilean_1', audio='x')
        vs = {'enable_scraper_priorities': True, 'scraper_priorities': {'Comet_1': 500}}
        self.assertEqual(deduplicate_results([zilean, comet], vs)[0]['source'], 'Comet_1 - tracker')
        flat = {'enable_scraper_priorities': True, 'Comet_1': '500'}
        self.assertEqual(deduplicate_results([zilean, comet], flat)[0]['source'], 'Comet_1 - tracker')
        off = {'enable_scraper_priorities': False, 'Comet_1': '500'}
        self.assertEqual(deduplicate_results([zilean, comet], off)[0]['source'], 'Zilean_1')

    def test_merge_fills_gaps_without_overwriting_release_fields(self):
        win = res('Comet_1', size=10.0, languages=['en'],
                  additional_metadata={'filename': 'a.mkv'})
        lose = res('Torrentio_1', size=2.5, seeders=40, languages=['en', 'fr'],
                   additional_metadata={'filename': 'b.mkv', 'bingeGroup': 'g'},
                   parsed_info={'x': 1}, indexer='TPB')
        [kept] = deduplicate_results([lose, win], prio(Comet_1=10))
        self.assertEqual(kept['source'], 'Comet_1')
        self.assertEqual(kept['size'], 10.0)
        self.assertEqual(kept['indexer'], '')
        self.assertEqual(kept['parsed_info'], {})
        self.assertEqual(kept['languages'], ['en', 'fr'])
        self.assertEqual(kept['additional_metadata'], {'filename': 'a.mkv', 'bingeGroup': 'g'})
        self.assertEqual(kept['seeders'], 40)
        self.assertNotIn('seeders', win)  # inputs not mutated

    def test_title_size_match_does_not_borrow_details(self):
        # Different torrents (different hashes) that share title + size: still one
        # result, but the other torrent's file name must not feed ranking.
        a = res('Comet_1', info_hash='b' * 40)
        b = res('Torrentio_1', info_hash='c' * 40, seeders=30, languages=['🇪🇸'],
                additional_metadata={'filename': 'other.mkv'})
        [kept] = deduplicate_results([b, a], prio(Comet_1=5))
        self.assertEqual(kept['source'], 'Comet_1')
        self.assertNotIn('additional_metadata', kept)
        self.assertNotIn('languages', kept)
        self.assertNotIn('seeders', kept)

    def test_protocol_and_guid_never_copied(self):
        a = res('Comet_1')
        b = res('Prowlarr_1', protocol='torrent', guid='g', torrent_url='http://p/1')
        [kept] = deduplicate_results([b, a], prio(Comet_1=5))
        self.assertEqual(kept['source'], 'Comet_1')
        for k in ('protocol', 'guid', 'torrent_url'):
            self.assertNotIn(k, kept)

    def test_hash_case_and_dn_param_still_match(self):
        tio = res('Torrentio_1', size=2.5)
        prowlarr = res('Prowlarr_1', size=30.0, info_hash=None, hash=H.upper(),
                       magnet=f'magnet:?xt=urn:btih:{H.upper()}&dn=Movie')
        self.assertEqual(len(deduplicate_results([tio, prowlarr])), 1)

    def test_title_size_match_with_different_links_keeps_one(self):
        comet = res('Comet_1')
        jk = res('Jackett_1', info_hash=None, magnet='http://jackett/dl/1', seeders=9,
                 torrent_url='http://jackett/dl/1')
        out = deduplicate_results([comet, jk])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]['source'], 'Jackett_1')
        # a third copy carrying the loser's magnet is still the same release
        again = res('Torrentio_1', size=99.0, title='other name')
        self.assertEqual(len(deduplicate_results([comet, jk, again])), 1)

    def test_none_and_bad_seeders(self):
        a = res('A_1', seeders=None)
        a['seeders'] = None
        b = res('B_1', seeders='n/a')
        self.assertEqual(len(deduplicate_results([a, b])), 1)

    def test_distinct_releases_and_no_links(self):
        a = res('A_1', info_hash='b' * 40)
        b = res('B_1', info_hash='c' * 40, title='Other.Movie')
        c = {'title': 'NoLink', 'size': 1.0, 'source': 'X_1'}
        d = {'title': 'nolink', 'size': 1.0, 'source': 'Y_1', 'seeders': 2}
        out = deduplicate_results([a, b, c, d])
        self.assertEqual([r['source'] for r in out], ['A_1', 'B_1', 'Y_1'])

    def test_nzb_url_identity(self):
        a = {'title': 'Show.S01E01', 'size': 1.0, 'nzb_url': 'u1', 'source': 'N_1'}
        b = {'title': 'Show.S01E01.x', 'size': 2.0, 'nzb_url': 'u1', 'source': 'N_1'}
        c = {'title': 'Show.S01E01.y', 'size': 3.0, 'nzb_url': 'u2', 'source': 'N_2'}
        self.assertEqual(len(deduplicate_results([a, b, c])), 2)

    def test_nzbs_from_two_indexers_with_same_name_and_size_both_kept(self):
        a = {'title': 'Show.S01E01', 'size': 1.0, 'nzb_url': 'https://slug/1', 'source': 'Slug'}
        b = {'title': 'Show.S01E01', 'size': 1.0, 'nzb_url': 'https://ninja/9', 'source': 'Ninja'}
        self.assertEqual(len(deduplicate_results([a, b])), 2)

    def test_nzb_and_torrent_with_same_name_and_size_both_kept(self):
        t = res('Torrentio_1', title='Show.S01E01', size=1.0)
        n = {'title': 'Show.S01E01', 'size': 1.0, 'nzb_url': 'https://slug/1', 'source': 'Slug'}
        self.assertEqual(len(deduplicate_results([t, n])), 2)

    def test_newznab_priority_picks_copy_of_same_nzb(self):
        a = {'title': 'Show.S01E01', 'size': 1.0, 'nzb_url': 'u', 'source': 'Geek'}
        b = {'title': 'Show.S01E01', 'size': 1.0, 'nzb_url': 'u', 'source': 'Slug'}
        self.assertEqual(deduplicate_results([a, b], prio(Slug=5))[0]['source'], 'Slug')

    def test_title_size_match_does_not_bridge_another_torrents_fields(self):
        # B matches A only on title+size (different hash). A later copy of B must not
        # be merged into A's group as the same torrent (its file name / languages).
        a = res('Zilean_1', info_hash='a' * 40)
        b = res('Jackett_1', info_hash='b' * 40)
        c = res('Torrentio_1', info_hash='b' * 40, languages=['fr'],
                additional_metadata={'filename': 'Other.Release.mkv'})
        out = deduplicate_results([a, b, c], prio(Zilean_1=10))
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]['info_hash'], 'a' * 40)
        self.assertNotIn('additional_metadata', out[0])
        self.assertNotIn('languages', out[0])

    def test_old_global_scraper_priority_is_ignored(self):
        # The Scrapers page no longer sets a priority; a leftover value must not count.
        a = res('Comet_1', note='same field count')
        b = res('Torrentio_1', scraper_priority=10)
        self.assertEqual(deduplicate_results([a, b])[0]['source'], 'Comet_1')


class VersionScraperPriorityTests(unittest.TestCase):
    def test_forms(self):
        r = {'source': 'Zilean_1 - x'}
        self.assertEqual(version_scraper_priority(r, {}), 0)
        self.assertEqual(version_scraper_priority(r, {'Zilean_1': '5'}), 0)
        on = {'enable_scraper_priorities': True}
        self.assertEqual(version_scraper_priority(r, {**on, 'scraper_priorities': {'Zilean_1': 7}}), 7)
        self.assertEqual(version_scraper_priority(r, {**on, 'Zilean_1': '9'}), 9)
        self.assertEqual(version_scraper_priority(r, {**on, 'Zilean_1': 'abc'}), 0)
        self.assertEqual(version_scraper_priority({'source': ''}, {**on, 'Zilean_1': '9'}), 0)


if __name__ == '__main__':
    unittest.main()
