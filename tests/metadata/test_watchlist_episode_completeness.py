"""Battery helpers behind two fixes from a 1.0.0 usenet-only report (Jayshai):

- get_aired_episode_count: an ended show stays on the Plex watchlist until every aired
  episode is collected (Kevin Can F**k Himself had S2 collected and S1 never added).
- tmdb_to_imdb(retry_cached_failure=True): a request doesn't fail for a day because one
  earlier lookup of the same TMDB ID failed and was cached.
"""
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_battery.app import direct_api
from cli_battery.app.database import Base, Item, Season, Episode, TMDBToIMDBMapping


class _Db(unittest.TestCase):
    def setUp(self):
        engine = create_engine('sqlite://')
        Base.metadata.create_all(engine)
        self.Session = sessionmaker(bind=engine, expire_on_commit=False)

        @contextmanager
        def managed_session():
            s = self.Session()
            try:
                yield s
                s.commit()
            finally:
                s.close()
        p = mock.patch.object(direct_api, 'managed_session', managed_session)
        p.start()
        self.addCleanup(p.stop)


class TestAiredEpisodeCount(_Db):
    def _show(self, imdb_id, seasons):
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with self.Session() as s:
            item = Item(imdb_id=imdb_id, title='Show', type='show')
            s.add(item)
            s.flush()
            for number, aired in seasons.items():
                season = Season(item_id=item.id, season_number=number)
                s.add(season)
                s.flush()
                for i, days in enumerate(aired, 1):
                    first = None if days is None else now + timedelta(days=days)
                    s.add(Episode(season_id=season.id, episode_number=i, first_aired=first))
            s.commit()

    def test_counts_aired_regular_episodes_only(self):
        self._show('tt9257258', {
            0: [-400, -300],                 # specials: left out
            1: [-1000] * 8,
            2: [-600] * 7 + [None],          # no air date: left out
            3: [-1, 30],                     # one aired, one future
        })
        self.assertEqual(direct_api.DirectAPI.get_aired_episode_count('tt9257258'), 16)

    def test_unknown_show_or_no_episodes_is_none(self):
        self.assertIsNone(direct_api.DirectAPI.get_aired_episode_count('tt0000404'))
        self._show('tt0000001', {})
        self.assertIsNone(direct_api.DirectAPI.get_aired_episode_count('tt0000001'))
        self.assertIsNone(direct_api.DirectAPI.get_aired_episode_count(None))


class TestRetryCachedFailure(_Db):
    def setUp(self):
        super().setUp()
        with self.Session() as s:
            s.add(TMDBToIMDBMapping(tmdb_id='99652', imdb_id=None, media_type='show',
                                    updated_at=datetime.now(timezone.utc)))
            s.commit()
        client = mock.Mock()
        client.convert_tmdb_to_imdb.return_value = ('tt9257258', 'tmdb')
        for target, value in (('_get_metadata_source_name', 'tmdb'),
                              ('_get_metadata_client', client)):
            p = mock.patch.object(direct_api, target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(direct_api.DirectAPI, '_validate_imdb_id_parallel',
                              return_value=('tt9257258', True))
        p.start()
        self.addCleanup(p.stop)

    def test_cached_failure_is_returned_by_default(self):
        self.assertEqual(direct_api.DirectAPI.tmdb_to_imdb('99652', media_type='show'), (None, 'battery'))

    def test_request_retries_a_cached_failure_and_stores_the_answer(self):
        imdb_id, _ = direct_api.DirectAPI.tmdb_to_imdb('99652', media_type='show', retry_cached_failure=True)
        self.assertEqual(imdb_id, 'tt9257258')
        with self.Session() as s:
            self.assertEqual(s.query(TMDBToIMDBMapping).filter_by(tmdb_id='99652').one().imdb_id, 'tt9257258')
        # Later default lookups now hit the stored success.
        self.assertEqual(direct_api.DirectAPI.tmdb_to_imdb('99652', media_type='show')[0], 'tt9257258')


if __name__ == '__main__':
    unittest.main()
