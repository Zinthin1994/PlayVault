import json
import time
import unittest
import urllib.parse
from unittest import mock

from tests import HOME  # noqa: F401
from evault import ratings


class Titles(unittest.TestCase):
    def test_norm(self):
        self.assertEqual(ratings.norm("Assassin’s Creed® Odyssey"), 'assassins creed odyssey')
        self.assertEqual(ratings.norm('Ori & the Blind Forest'), 'ori and the blind forest')

    def test_strip_edition(self):
        self.assertEqual(ratings.strip_edition('Control Ultimate Edition'), 'Control')
        self.assertEqual(ratings.strip_edition('The Witcher 3: Wild Hunt - Game of the Year Edition'),
                         'The Witcher 3: Wild Hunt')
        self.assertEqual(ratings.strip_edition('Gold'), 'Gold')  # never strips a title down to nothing

    def test_similarity(self):
        self.assertEqual(ratings.similarity('Hades', 'HADES'), 1.0)
        self.assertGreaterEqual(ratings.similarity('Spider Man', 'SpiderMan'), 0.98)
        self.assertLess(ratings.similarity('Hades', 'Hades II'), 0.84 + 0.1)

    def test_steamdb_rating(self):
        self.assertIsNone(ratings.steamdb_rating(0, 0))
        few = ratings.steamdb_rating(2, 2)
        many = ratings.steamdb_rating(9500, 10000)
        self.assertLess(few, many)
        self.assertTrue(50 < few < 100)


def _reply(status, body):
    return lambda url, timeout=20: (status, body)


class Offline(unittest.TestCase):
    """Network failures must not be cached as 'no Steam match' (that used to stick for 3 days)."""

    def test_search_failure_raises(self):
        with mock.patch.object(ratings, 'http_json', _reply(0, None)), \
             mock.patch.object(ratings.time, 'sleep'):
            with self.assertRaises(ratings.SteamUnreachable):
                ratings.best_match('Hades')

    def test_rate_limit_raises(self):
        with mock.patch.object(ratings, 'http_json', _reply(429, None)), \
             mock.patch.object(ratings.time, 'sleep'):
            with self.assertRaises(ratings.SteamUnreachable):
                ratings.best_match('Hades')

    def test_empty_results_are_a_real_no_match(self):
        with mock.patch.object(ratings, 'http_json', _reply(200, {'items': []})), \
             mock.patch.object(ratings.time, 'sleep'):
            self.assertEqual(ratings.best_match('Some Obscure Game'), (None, 0.0))

    def test_ui_search_still_returns_a_list(self):
        with mock.patch.object(ratings, 'http_json', _reply(0, None)):
            self.assertEqual(ratings.steam_search('Hades'), [])

    def test_good_match(self):
        body = {'items': [{'id': 1145360, 'name': 'Hades', 'type': 'app'},
                          {'id': 1145350, 'name': 'Hades II', 'type': 'app'}]}
        with mock.patch.object(ratings, 'http_json', _reply(200, body)), \
             mock.patch.object(ratings.time, 'sleep'):
            match, score = ratings.best_match('Hades')
        self.assertEqual(match['id'], 1145360)
        self.assertEqual(score, 1.0)

    def test_manual_match_with_no_data_is_not_cached(self):
        r = make()
        r.request('gog_1', 'Hades', rematch=True, steam_appid=1145360)
        with mock.patch.object(ratings, 'http_json', _reply(0, None)):
            with self.assertRaises(ratings.SteamUnreachable):
                step(r)
        self.assertEqual(r.cache, {})
        self.assertEqual(r.pending(), 1)  # still queued


def make(cache=None):
    r = ratings.Ratings(start=False)  # no worker thread
    r.cache = cache or {}
    r.awacy_index = {'ns': {}, 'steam': {}, 'name': {}}
    return r


def step(r):
    """One round of the worker loop."""
    batch = r._next_batch()
    try:
        with mock.patch.object(ratings.time, 'sleep'), mock.patch.object(ratings, 'write_json'):
            r._process(batch)
    except ratings.SteamUnreachable:
        r._requeue(batch)
        raise
    finally:
        r.active.clear()
    return [x['app'] for x in batch]


def rated(sid, age_days=0, **kw):
    return {'v': ratings.FORMAT, 'fetched': time.time() - age_days * 86400, 'steam_appid': sid, 'hint': None,
            'reviews_lang': 'english', 'status': 'ok', 'reviews': {'total': 10, 'pct': 90},
            'protondb': {'tier': 'gold'}, 'details': {'genres': ['RPG']}, **kw}


class Steam:
    """Fake network: answers for GetItems, ProtonDB, appdetails and the store search."""

    def __init__(self, protondb=200, reviews=True):
        self.urls, self.protondb, self.reviews = [], protondb, reviews

    def __call__(self, url, timeout=20):
        self.urls.append(url)
        if 'GetItems' in url:
            q = json.loads(urllib.parse.parse_qs(urllib.parse.urlparse(url).query)['input_json'][0])
            return 200, {'response': {'store_items': [
                {'success': 1, 'appid': i['appid'], 'name': f'Game {i["appid"]}',
                 'platforms': {'steam_deck_compat_category': 3},
                 **({'reviews': {'summary_filtered': {'review_count': 200, 'percent_positive': 80, 'review_score': 8,
                                                      'review_score_label': 'Very Positive'}}} if self.reviews else {})}
                for i in q['ids']]}}
        if 'protondb' in url:
            return self.protondb, {'tier': 'platinum', 'total': 9} if self.protondb == 200 else None
        if 'storesearch' in url:
            return 200, {'items': [{'id': 7, 'name': 'New Game', 'type': 'app'}]}
        return 200, {'7': {'success': True, 'data': {}}}

    def count(self, what):
        return sum(what in u for u in self.urls)


class Refresh(unittest.TestCase):
    def test_adding_a_game_only_fetches_that_game(self):
        r = make({f'g{i}': rated(i, age_days=11) for i in range(1, 600)})
        for i in range(1, 600):
            self.assertFalse(r.request(f'g{i}', f'Game {i}'))
        self.assertTrue(r.request('new', 'New Game'))
        self.assertEqual(r.pending(), 1)
        with mock.patch.object(ratings, 'http_json', Steam()):
            self.assertEqual(step(r), ['new'])
        self.assertEqual(r.cache['new']['steam_appid'], 7)
        self.assertFalse(r.first or r.stale)

    def test_expiry_is_spread_out(self):
        apps = [f'g{i}' for i in range(600)]
        due = [sum(ratings.max_age(a, {'steam_appid': 1}) < d * 86400 for a in apps) for d in (22, 30, 38)]
        self.assertEqual((due[0], due[2]), (0, 600))
        self.assertTrue(200 < due[1] < 400)

    def test_new_game_goes_before_stale_ones_and_refreshes_are_silent(self):
        r = make({f'g{i}': rated(i, age_days=60) for i in range(1, 121)})
        for i in range(1, 121):
            self.assertTrue(r.request(f'g{i}', f'Game {i}'))
        self.assertEqual(r.pending(), 0)
        r.request('new', 'New Game')
        self.assertEqual(r.pending(), 1)
        net = Steam()
        with mock.patch.object(ratings, 'http_json', net):
            self.assertEqual(step(r), ['new'])
            self.assertEqual([len(step(r)) for _ in range(6)], [20] * 6)
        self.assertEqual(net.count('GetItems'), 7)
        self.assertEqual(net.count('storesearch'), 1)   # known games aren't searched again
        self.assertEqual(net.count('appdetails'), 1)    # nor are their genres fetched again
        self.assertEqual(r.cache['g1']['reviews']['pct'], 80)
        self.assertEqual(r.cache['g1']['deck']['label'], 'Verified')
        self.assertFalse(r.request('g1', 'Game 1'))

    def test_entries_from_older_versions_are_refreshed_once(self):
        old = rated(5, reviews=None)
        del old['v']
        r = make({'a': old})
        self.assertTrue(r.request('a', 'A'))
        with mock.patch.object(ratings, 'http_json', Steam()):
            step(r)
        self.assertEqual(r.cache['a']['reviews']['total'], 200)
        self.assertFalse(r.request('a', 'A'))

    def test_failed_lookups_keep_the_old_data(self):
        r = make({'a': rated(5, age_days=60)})
        r.request('a', 'A')
        with mock.patch.object(ratings, 'http_json', Steam(protondb=503, reviews=False)):
            step(r)
        a = r.cache['a']
        self.assertEqual((a['reviews']['pct'], a['protondb']['tier'], a['partial']), (90, 'gold', True))
        a['fetched'] -= 2 * 86400
        self.assertTrue(r.request('a', 'A'))  # retried soon, not in a month

    def test_picking_a_match_replaces_a_queued_refresh(self):
        r = make({'a': rated(5, age_days=60)})
        r.request('a', 'A')
        self.assertTrue(r.request('a', 'A', rematch=True, steam_appid=9))
        with mock.patch.object(ratings, 'http_json', Steam()):
            step(r)
        self.assertEqual((r.cache['a']['steam_appid'], r.cache['a']['manual']), (9, True))
        self.assertFalse(r.first or r.stale)

    def test_review_language(self):
        item = {'reviews': {'summary_filtered': {'review_count': 100, 'percent_positive': 50},
                            'summary_language_specific': {'review_count': 40, 'percent_positive': 75}}}
        self.assertEqual(ratings._reviews(item, 'english')['total'], 40)
        self.assertEqual(ratings._reviews(item, 'all')['total'], 100)
        del item['reviews']['summary_language_specific']
        self.assertEqual((ratings._reviews(item, 'english')['total'], ratings._reviews(item, 'english')['lang']), (100, 'all'))
        self.assertIsNone(ratings._reviews({}, 'english'))


if __name__ == '__main__':
    unittest.main()
