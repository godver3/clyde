"""Version settings are kept and honoured everywhere they apply.

Audit 2026-11-30: disabling a scraper deleted its per-version priorities; the
Scraper Tester saved test settings into config.json and its Save replaced the
whole version; the anime similarity threshold was forced to >= 0.80; the
short-title threshold replaced a stricter version setting; the Upgrade Hub
ignored size / bitrate limits and the foreign-language penalty; missing keys
used each reader's own fallback instead of the schema default.
"""
import unittest
from unittest import mock

from PTT import parse_title

import database  # noqa: F401  (app import order; avoids a circular import)


def _config():
    return {
        'Scrapers': {'Comet_1': {'type': 'Comet', 'enabled': False},
                     'Torrentio_1': {'type': 'Torrentio', 'enabled': True}},
        'Scraping': {'versions': {'1080p': {
            'display_name': '1080p', 'enable_scraper_priorities': True,
            'Comet_1': 50, 'Torrentio_1': 20, 'Gone_1': 9,
            'scraper_priorities': {'Comet_1': 5, 'Gone_1': 1},
            'max_size_gb': None,
        }}},
    }


class DisabledScraperPrioritiesKept(unittest.TestCase):
    def test_get_version_settings_keeps_disabled_drops_removed(self):
        from queues import config_manager as cm
        with mock.patch.object(cm, 'load_config', return_value=_config()):
            vs = cm.get_version_settings('1080p')
        self.assertEqual(vs['Comet_1'], 50)
        self.assertEqual(vs['scraper_priorities'], {'Comet_1': 5})
        self.assertNotIn('Gone_1', vs)
        self.assertEqual(vs['max_size_gb'], float('inf'))  # logic callers never get ''

    def test_display_form_gets_blank_unlimited(self):
        from queues import config_manager as cm
        cfg = _config()
        cfg['Scraping']['versions']['1080p']['max_size_gb'] = float('inf')
        with mock.patch.object(cm, 'load_config', return_value=cfg):
            vs = cm.get_version_settings('1080p', for_display=True)
        self.assertEqual(vs['max_size_gb'], '')
        self.assertEqual(vs['max_bitrate_mbps'], '')  # schema default inf, shown blank

    def test_startup_cleanup_keeps_disabled_scraper_keys(self):
        from routes.settings_routes import _common
        cfg = _config()
        with mock.patch.object(_common, 'load_config', return_value=cfg), \
                mock.patch.object(_common, 'save_config') as save:
            _common.migrate_clean_stale_scraper_keys_from_versions()
        v = cfg['Scraping']['versions']['1080p']
        self.assertEqual(v['Comet_1'], 50)
        self.assertNotIn('Gone_1', v)
        save.assert_called_once()


class SchemaDefaults(unittest.TestCase):
    def test_missing_keys_get_schema_defaults(self):
        from queues.config_manager import apply_version_defaults, version_schema_defaults
        defaults = version_schema_defaults()
        out = apply_version_defaults({'resolution_weight': 5})
        self.assertEqual(out['resolution_weight'], 5)
        self.assertEqual(out['size_weight'], defaults['size_weight'])
        self.assertEqual(out['similarity_threshold'], defaults['similarity_threshold'])
        self.assertEqual(set(defaults) - set(out), set())

    def test_new_default_version_has_every_setting(self):
        from queues.config_manager import version_schema_defaults
        from routes.settings_routes import build_default_version
        built = build_default_version()
        self.assertEqual(set(version_schema_defaults()) - set(built), set())
        self.assertIsNone(built['max_size_gb'])  # blank = unlimited, JSON-safe


class TesterSave(unittest.TestCase):
    def test_save_merges_into_existing_version(self):
        from flask import Flask
        from routes.settings_routes import versions as v
        app = Flask(__name__)
        cfg = _config()
        view = v.save_version_settings
        while hasattr(view, '__wrapped__'):
            view = view.__wrapped__
        with mock.patch.object(v, 'load_config', return_value=cfg), mock.patch.object(v, 'save_config'):
            with app.test_request_context(method='POST', json={
                    'version': '1080p', 'settings': {'size_weight': 2, 'max_size_gb': None}}):
                view()
        saved = cfg['Scraping']['versions']['1080p']
        self.assertEqual(saved['size_weight'], 2)
        self.assertEqual(saved['display_name'], '1080p')
        self.assertEqual(saved['Comet_1'], 50)


class TesterRunDoesNotWriteConfig(unittest.TestCase):
    def test_run_scrape_passes_override_and_never_saves(self):
        from flask import Flask
        from routes.scraper_routes import tester
        app = Flask(__name__)
        calls = []

        def fake_scrape(*args, version_settings_override=None, **kwargs):
            calls.append(version_settings_override)
            return [], []

        view = tester.run_scrape
        while hasattr(view, '__wrapped__'):
            view = view.__wrapped__
        with mock.patch.object(tester, 'scrape', side_effect=fake_scrape), \
                mock.patch.object(tester, 'load_config', return_value=_config()), \
                mock.patch('utilities.settings.save_config') as save:
            with app.test_request_context(method='POST', json={
                    'title': 'Movie', 'year': 2020, 'movie_or_episode': 'movie', 'version': '1080p',
                    'modifiedSettings': {'size_weight': 9}, 'skip_cache_check': True}):
                view()
        save.assert_not_called()
        self.assertIsNone(calls[0])
        self.assertEqual(calls[1]['size_weight'], 9)


VERSION = {"similarity_threshold": 0.85, "max_resolution": "1080p", "resolution_wanted": "<=",
           "min_size_gb": 0.01, "max_size_gb": None}


def _passes(query, title, version):
    from scraper.functions.filter_results import filter_results
    r = {"title": title, "original_title": title, "size": 1.0, "parsed_info": parse_title(title),
         "scraper_type": "Torrentio", "scraper_instance": "Torrentio_1", "magnet": "magnet:?xt=urn:btih:" + "a" * 40}
    passed, _ = filter_results([r], "1", query, 2023, "episode", 1, 1, False, version, 24, 12, {1: 12},
                               ["anime"], imdb_id="tt1")
    return bool(passed)


class SimilarityThresholds(unittest.TestCase):
    def test_low_anime_threshold_is_honoured(self):
        title = "Frieren S01E01 1080p WEB x264-GRP"
        self.assertTrue(_passes("Sousou no Frieren", title, {**VERSION, "similarity_threshold_anime": 0.5}))
        self.assertFalse(_passes("Sousou no Frieren", title, {**VERSION, "similarity_threshold_anime": 0.8}))

    def test_short_title_floor_never_loosens_version_setting(self):
        from scraper.functions.filter_results import title_similarity_threshold as t
        self.assertEqual(t(0.75, 9, False), 0.85)   # floor applies
        self.assertEqual(t(0.97, 9, False), 0.97)   # stricter setting kept (was 0.85)
        self.assertEqual(t(0.75, 4, False), 1.0)
        self.assertEqual(t(0.75, 20, False), 0.75)
        self.assertEqual(t(0.5, 4, True), 0.5)      # anime: no floor


class UpgradeHubLimits(unittest.TestCase):
    def _gate(self, candidates, vs, **kw):
        from database.zilean_upgrade import _apply_version_hard_filters
        for c in candidates:
            c.setdefault('parsed_info', {'resolution': '1080p'})
        return [c['title'] for c in _apply_version_hard_filters(candidates, vs, **kw)]

    def test_size_limits(self):
        vs = {'max_resolution': '2160p', 'resolution_wanted': '<=', 'min_size_gb': 1, 'max_size_gb': 20}
        cands = [{'title': 'small', 'size': 0.5}, {'title': 'ok', 'size': 10}, {'title': 'big', 'size': 40}]
        self.assertEqual(self._gate(cands, vs), ['ok'])

    def test_blank_max_is_unlimited(self):
        vs = {'max_resolution': '2160p', 'resolution_wanted': '<=', 'min_size_gb': 0, 'max_size_gb': ''}
        self.assertEqual(self._gate([{'title': 'big', 'size': 90}], vs), ['big'])

    def test_season_pack_size_is_per_episode(self):
        vs = {'max_resolution': '2160p', 'resolution_wanted': '<=', 'max_size_gb': 5}
        self.assertEqual(self._gate([{'title': 'pack', 'size': 40}], vs, pack_episodes=10), ['pack'])
        self.assertEqual(self._gate([{'title': 'pack', 'size': 40}], vs), [])

    def test_bitrate_limits_need_runtime(self):
        vs = {'max_resolution': '2160p', 'resolution_wanted': '<=', 'max_bitrate_mbps': 18}
        remux = {'title': 'remux', 'size': 35.0}  # ~29 Mbps over 2 h
        self.assertEqual(self._gate([dict(remux)], vs, runtime_minutes=120), [])
        self.assertEqual(self._gate([dict(remux)], vs), ['remux'])  # unknown runtime: not checked

    def test_runtime_found_like_a_normal_scrape(self):
        from database import zilean_upgrade as zu
        import database.database_reading as dr
        import metadata.metadata as md
        zu._runtime_cache.clear()
        with mock.patch.object(dr, 'get_episode_runtime', return_value=44.6) as ep, \
                mock.patch.object(dr, 'get_movie_runtime', return_value=None), \
                mock.patch.object(md, 'get_metadata', return_value={'runtime': 118}) as meta:
            # own runtime wins
            self.assertEqual(zu._item_runtime({'type': 'movie', 'tmdb_id': 1, 'runtime': 90}), 90)
            # episode without one: the show's average episode runtime
            self.assertEqual(zu._item_runtime({'type': 'episode', 'tmdb_id': 2, 'runtime': None}), 44)
            # cached per show
            zu._item_runtime({'type': 'episode', 'tmdb_id': 2})
            self.assertEqual(ep.call_count, 1)
            # movie the library doesn't know: metadata
            self.assertEqual(zu._item_runtime({'type': 'movie', 'tmdb_id': 3, 'runtime': 0}), 118)
            meta.assert_called_once()
        zu._runtime_cache.clear()
        with mock.patch.object(dr, 'get_movie_runtime', return_value=None), \
                mock.patch.object(md, 'get_metadata', return_value={'runtime': 0}), \
                mock.patch.object(md, 'get_tmdb_metadata', return_value={'runtime': 106}):
            # Battery has a stale TVDB 0 (Whalefall): TMDB's runtime is used
            self.assertEqual(zu._item_runtime({'type': 'movie', 'tmdb_id': 5}), 106)
        zu._runtime_cache.clear()
        with mock.patch.object(dr, 'get_movie_runtime', return_value=None), \
                mock.patch.object(md, 'get_metadata', return_value={'runtime': 1}), \
                mock.patch.object(md, 'get_tmdb_metadata', return_value=None):
            # nothing plausible anywhere (TVDB placeholder 1): skip the bitrate limit
            self.assertIsNone(zu._item_runtime({'type': 'movie', 'tmdb_id': 4}))
        zu._runtime_cache.clear()

    def test_scrape_bitrate_runtime_falls_back_to_tmdb(self):
        import scraper.functions.file_processing as fp
        import metadata.metadata as md
        item = {'media_type': 'movie', 'tmdb_id': '1255833', 'imdb_id': 'tt28535715', 'title': 'Whalefall'}
        with mock.patch.object(fp, 'get_movie_runtime', return_value=None), \
                mock.patch.object(md, 'get_metadata', return_value={'runtime': 0}), \
                mock.patch.object(md, 'get_tmdb_metadata', return_value={'runtime': 106}):
            [out] = fp.get_media_info_for_bitrate([dict(item)])
        self.assertEqual(out['runtime'], 106)

    def test_foreign_only_release_penalised_in_upgrade_mode(self):
        from scraper.functions.rank_results import rank_result_key
        title = 'Movie.2020.GERMAN.1080p.BluRay.x264-GRP'
        r = {'title': title, 'original_title': title, 'parsed_info': parse_title(title), 'size': 8.0}
        rank_result_key(r, [r], 'Movie', 2020, None, None, False, 'movie',
                        {'max_resolution': '1080p', 'foreign_language_penalty': 100},
                        preferred_language='en', upgrade_mode=True)
        self.assertLess(r['score_breakdown']['foreign_language_penalty'], 0)


if __name__ == '__main__':
    unittest.main()
