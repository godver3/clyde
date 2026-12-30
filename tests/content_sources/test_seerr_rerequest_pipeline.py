"""A Seerr request made after Curtain Call deleted a title must reach add_wanted_items with its
request time, so _lift_for_new_request can lift Curtain Call's blacklist entry.

Before: the poll path put `requested_at` on the raw item, but process_metadata rebuilt every
item from fetched metadata and dropped it; the webhook path never set it; and the content-source
cache skipped a re-request of a recently processed title for up to 18 hours.
"""
import unittest
from datetime import datetime, timedelta
from unittest import mock

import database  # noqa: F401  (app import order; avoids a circular import)
from content_checkers import content_cache_management as ccm


class EpisodeCarriesRequestTimeTests(unittest.TestCase):
    def test_episode_item_keeps_requested_at(self):
        from metadata.metadata import create_episode_item
        show = {'imdb_id': 'tt1', 'tmdb_id': '5', 'title': 'Show', 'year': 2020,
                'requested_at': '2026-11-30T12:00:00Z'}
        ep = create_episode_item(show, 1, 1, {'title': 'Pilot', 'first_aired': None}, False)
        self.assertEqual(ep['requested_at'], '2026-11-30T12:00:00Z')


class WebhookStampsRequestTimeTests(unittest.TestCase):
    def setUp(self):
        self.added = []
        runner = mock.Mock()
        runner.return_value.get_content_sources.return_value = {
            'Overseerr_1': {'enabled': True, 'versions': {'1080p': True}, 'allowed_requesters': ['__all__']},
            'Agregarr_1': {'enabled': True, 'versions': {'1080p': True}},
        }
        movie = {'imdb_id': 'tt1', 'tmdb_id': 5, 'title': 'Gone', 'media_type': 'movie'}
        for p in (
            mock.patch('queues.run_program.ProgramRunner', runner),
            mock.patch('metadata.metadata.process_metadata', return_value={'movies': [dict(movie)], 'episodes': []}),
            mock.patch('database.add_wanted_items', side_effect=lambda items, *a, **k: self.added.extend(items)),
        ):
            p.start()
            self.addCleanup(p.stop)

    def send(self, notification_type, requester='alice'):
        from queues.run_program import process_overseerr_webhook
        process_overseerr_webhook({
            'notification_type': notification_type, 'subject': 'Gone',
            'media': {'media_type': 'movie', 'tmdbId': 5},
            'request': {'request_id': 9, 'requestedBy_username': requester},
        })
        return self.added[-1]

    def test_request_events_carry_the_time(self):
        for kind in ('MEDIA_PENDING', 'MEDIA_AUTO_APPROVED', 'MEDIA_APPROVED'):
            item = self.send(kind)
            stamped = datetime.strptime(item['requested_at'], '%Y-%m-%dT%H:%M:%SZ')
            self.assertLess(abs(stamped - datetime.utcnow()), timedelta(minutes=1), kind)

    def test_other_events_and_agregarr_do_not(self):
        self.assertNotIn('requested_at', self.send('MEDIA_AVAILABLE'))
        self.assertNotIn('requested_at', self.send('MEDIA_PENDING', requester='Agregarr'))


class ContentCacheRequestIdTests(unittest.TestCase):
    def item(self, rid):
        return {'tmdb_id': '5', 'media_type': 'movie', 'overseerr_request_id': rid}

    def test_same_request_is_skipped_new_request_is_processed(self):
        cache = {}
        ccm.update_cache_for_item(self.item(10), 'Overseerr_1', cache)
        self.assertFalse(ccm.should_process_item(self.item(10), 'Overseerr_1', cache))
        self.assertTrue(ccm.should_process_item(self.item(11), 'Overseerr_1', cache))

    def test_two_requests_for_one_title_settle_after_one_pass(self):
        cache = {}
        for rid in (10, 11):
            ccm.update_cache_for_item(self.item(rid), 'Overseerr_1', cache)
        self.assertFalse(ccm.should_process_item(self.item(10), 'Overseerr_1', cache))
        self.assertFalse(ccm.should_process_item(self.item(11), 'Overseerr_1', cache))

    def test_entry_from_before_the_upgrade_knows_its_one_id(self):
        key = ccm.create_cache_key(self.item(10), 'Overseerr_1')
        cache = {key: {'timestamp': datetime.now(), 'expiry_duration_hours': 12, 'data': self.item(10)}}
        self.assertFalse(ccm.should_process_item(self.item(10), 'Overseerr_1', cache))
        self.assertTrue(ccm.should_process_item(self.item(11), 'Overseerr_1', cache))

    def test_non_seerr_items_unchanged(self):
        cache = {}
        plain = {'imdb_id': 'tt1', 'media_type': 'movie'}
        ccm.update_cache_for_item(plain, 'Trakt_1', cache)
        self.assertFalse(ccm.should_process_item(plain, 'Trakt_1', cache))
        self.assertNotIn('request_ids', cache[ccm.create_cache_key(plain, 'Trakt_1')])


if __name__ == '__main__':
    unittest.main()
