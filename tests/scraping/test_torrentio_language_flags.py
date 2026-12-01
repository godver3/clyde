"""Torrentio language flags are kept whole.

A flag is two regional-indicator letters (🇪🇸 = 🇪 + 🇸). The regex was a
character class, so "🇪🇸 / 🇬🇧" came out as ['🇸', '🇪', '🇧', '🇬'].
"""
import unittest


class TorrentioFlagTests(unittest.TestCase):
    def test_flags_kept_whole(self):
        from scraper.torrentio import parse_results
        stream = {'title': 'La.Matanza.de.Texas.1080p\n👤 12 💾 10.7 GB ⚙️ MejorTorrent\n🇪🇸 / 🇬🇧',
                  'infoHash': 'a' * 40, 'behaviorHints': {}}
        [result] = parse_results([stream], 'Torrentio_1')
        self.assertEqual(sorted(result['languages']), ['🇪🇸', '🇬🇧'])


if __name__ == '__main__':
    unittest.main()
