"""Steam ratings, ProtonDB tiers, Steam Deck status and anti-cheat info for Epic titles.

Each Epic title is matched to a Steam app id via the Steam store search, then:
  - Steam reviews, Deck compatibility
                        api.steampowered.com/IStoreBrowseService/GetItems (many games per request)
  - ProtonDB summary    protondb.com/api/v1/reports/summaries/<id>.json
  - genres/metacritic   store.steampowered.com/api/appdetails
  - anti-cheat status   AreWeAntiCheatYet games.json (matched by Epic namespace / Steam id / name)
Everything is cached in data/ratings.json and refreshed about once a month in the background,
each game on its own day. New games are looked up before old ones are refreshed.
"""
import collections
import difflib
import json
import math
import re
import threading
import time
import urllib.parse
import zlib

from . import paths
from .util import read_json, write_json, http_json, log

TTL = 30 * 86400
NOMATCH_TTL = 14 * 86400
PARTIAL_TTL = 86400     # one of the lookups failed: retry the next day
FORMAT = 2              # entries written by older versions are refreshed once (they lack review scores)
BATCH = 20               # small enough that a new game doesn't wait long behind a refresh
ITEMS_URL = 'https://api.steampowered.com/IStoreBrowseService/GetItems/v1/'
AWACY_URL = 'https://raw.githubusercontent.com/AreWeAntiCheatYet/AreWeAntiCheatYet/HEAD/games.json'
REQUEST_GAP = 0.35  # seconds between Steam requests; keeps us well under rate limits

DECK = {0: 'Unknown', 1: 'Unsupported', 2: 'Playable', 3: 'Verified'}

_EDITION = re.compile(
    r"\s*[-:–—]?\s*\(?(the\s+)?(game of the year|goty|definitive|complete|deluxe|digital deluxe|"
    r"ultimate|standard|enhanced|gold|premium|special|anniversary|collector'?s|director'?s cut|"
    r"legendary|royal|launch|base|steam|epic)(\s+edition)?\)?\s*$", re.I)


def norm(s):
    s = (s or '').lower()
    s = s.replace('&', ' and ')
    s = re.sub(r'[™®©]', '', s)
    s = re.sub(r"['’]", '', s)
    s = re.sub(r'[^a-z0-9]+', ' ', s)
    return re.sub(r'\s+', ' ', s).strip()


def strip_edition(title):
    t = (title or '').strip()
    for _ in range(2):
        t2 = _EDITION.sub('', t).strip()
        if t2 == t or not t2:
            break
        t = t2
    t = re.sub(r'\s+edition$', '', t, flags=re.I).strip()
    return t or title


def similarity(a, b):
    na, nb = norm(a), norm(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    ratio = difflib.SequenceMatcher(None, na, nb).ratio()
    if na.replace(' ', '') == nb.replace(' ', ''):
        ratio = max(ratio, 0.98)
    return ratio


class SteamUnreachable(RuntimeError):
    """Steam didn't answer (offline, rate limited, 5xx). Results must not be cached as 'no match'."""


def _search(term, country):
    """Store search results, or None when Steam couldn't be reached."""
    q = urllib.parse.quote(term)
    status, data = http_json(f'https://store.steampowered.com/api/storesearch/?term={q}&cc={country}&l=en')
    if status != 200 or data is None:
        return None
    return [{'id': it['id'], 'name': it.get('name', ''), 'image': it.get('tiny_image', '')}
            for it in data.get('items', []) if it.get('type') == 'app' and it.get('id')]


def steam_search(term, country='us'):
    return _search(term, country) or []


def best_match(title, country='us'):
    variants = []
    for v in (strip_edition(title), title):
        if v and v not in variants:
            variants.append(v)
    best = (0.0, None)
    for term in variants:
        results = _search(term, country)
        if results is None:
            raise SteamUnreachable(f'Steam search for {term!r} failed')
        for it in results[:10]:
            score = max(similarity(v, it['name']) for v in variants)
            # edition-insensitive match counts slightly less, so an exact title wins ties
            score = max(score, 0.97 * similarity(strip_edition(title), strip_edition(it['name'])))
            if score > best[0]:
                best = (score, it)
        if best[0] >= 0.97:
            break
        time.sleep(REQUEST_GAP)
    if best[1] and best[0] >= 0.84:
        return best[1], best[0]
    return None, best[0]


def _reviews(item, language):
    """Review summary of a GetItems entry, or None if Steam sent no review data at all."""
    r = item.get('reviews')
    if r is None:
        return None
    # like the store page: the score for your language, or the overall one for games with too few
    # reviews to have a score per language
    s, lang = r.get('summary_language_specific'), language
    if language == 'all' or not s:
        s, lang = r.get('summary_filtered') or {}, 'all'
    total, pct = s.get('review_count') or 0, s.get('percent_positive') or 0
    pos = round(total * pct / 100)
    return {
        'desc': s.get('review_score_label') or ('No user reviews' if not total else ''),
        'score': s.get('review_score') or 0,  # 1..9, 9 = Overwhelmingly Positive
        'positive': pos,
        'negative': total - pos,
        'total': total,
        'pct': pct if total else None,
        'lang': lang,
    }


def fetch_store_items(appids, language='english', country='us'):
    """{appid: {'name', 'reviews', 'deck'}} for up to BATCH games in one request.
    Games Steam doesn't return are left out. Raises SteamUnreachable if Steam didn't answer."""
    query = {'ids': [{'appid': int(a)} for a in appids],
             'context': {'language': 'english' if language == 'all' else language, 'country_code': country.upper()},
             'data_request': {'include_reviews': True, 'include_platforms': True}}
    status, d = http_json(f'{ITEMS_URL}?input_json={urllib.parse.quote(json.dumps(query))}', timeout=30)
    items = ((d or {}).get('response') or {}).get('store_items')
    if status != 200 or items is None:
        raise SteamUnreachable(f'Steam store data request failed ({status or "network error"})')
    out = {}
    for it in items:
        if it.get('success') != 1:
            continue
        cat = (it.get('platforms') or {}).get('steam_deck_compat_category')
        out[int(it.get('appid') or it['id'])] = {
            'name': it.get('name'), 'reviews': _reviews(it, language),
            'deck': None if cat is None else {'category': cat, 'label': DECK.get(cat, 'Unknown')}}
    if len(appids) >= 5 and not any(x['reviews'] for x in out.values()):
        log.warning('Steam returned no review data for %d games - has its API changed?', len(appids))
    return out


def steamdb_rating(positive, total):
    """SteamDB's review rating: pulls scores with few reviews toward 50%, so 2/2 positive
    (64%) doesn't outrank a well-loved game with thousands of reviews."""
    if not total:
        return None
    avg = positive / total
    return round(100 * (avg - (avg - 0.5) * 2 ** (-math.log10(total + 1))))


def fetch_protondb(appid):
    """(answered, summary). A 404 is a real answer: nobody has reported on the game yet."""
    status, d = http_json(f'https://www.protondb.com/api/v1/reports/summaries/{appid}.json')
    if not d:
        return status == 404, None
    return True, {'tier': d.get('tier'), 'trending': d.get('trendingTier'), 'best': d.get('bestReportedTier'),
                  'confidence': d.get('confidence'), 'total': d.get('total')}


def fetch_details(appid, country='us'):
    """(answered, details). Unlisted games have no details."""
    status, d = http_json(f'https://store.steampowered.com/api/appdetails?appids={appid}'
                          f'&cc={country}&l=en&filters=genres,metacritic,release_date')
    if status != 200 or not isinstance(d, dict):
        return False, None
    entry = d.get(str(appid)) or {}
    if not entry.get('success'):
        return True, None
    data = entry.get('data') or {}
    if isinstance(data, list):
        data = {}
    return True, {
        'genres': [g.get('description') for g in data.get('genres', []) if g.get('description')],
        'metacritic': (data.get('metacritic') or {}).get('score'),
        'release_date': (data.get('release_date') or {}).get('date'),
    }


def max_age(app_name, entry):
    """Seconds until an entry needs a refresh. Spread per game (75-125%), so a library that was
    fetched in one go doesn't expire in one go."""
    if entry.get('partial'):
        return PARTIAL_TTL
    spread = 0.75 + 0.5 * (zlib.crc32(app_name.encode('utf-8')) % 1000) / 1000
    return (TTL if entry.get('steam_appid') else NOMATCH_TTL) * spread


class Ratings:
    def __init__(self, on_update=None, start=True):
        self.lock = threading.RLock()
        self.cache = read_json(paths.RATINGS, {}) or {}
        self.first = collections.deque()   # never rated yet, or asked for by the user
        self.stale = collections.deque()   # refreshes of ratings we already show
        self.queued = {}                   # app -> True if the UI should show it as pending
        self.active = {}                   # same, for the batch being fetched right now
        self.cv = threading.Condition(self.lock)
        self.on_update = on_update or (lambda: None)
        self.awacy_index = None
        self.country = 'us'
        self.lang = 'english'
        self.enabled = True
        if start:
            threading.Thread(target=self._worker, name='ratings', daemon=True).start()

    # ------------------------------------------------------------ public
    def get(self, app_name):
        with self.lock:
            return dict(self.cache.get(app_name) or {})

    def snapshot(self):
        with self.lock:
            return {k: dict(v) for k, v in self.cache.items()}

    def pending(self):
        """Games without ratings yet, or whose refresh the user asked for. Routine refreshes are
        silent: the old ratings stay on screen until the new ones arrive."""
        with self.lock:
            return len({a for d in (self.queued, self.active) for a, shown in d.items() if shown})

    def _is_fresh(self, app_name, cur, steam_appid, hint):
        if cur.get('v') != FORMAT or cur.get('reviews_lang', 'all') != self.lang:
            return False
        if time.time() - cur.get('fetched', 0) >= max_age(app_name, cur):
            return False
        if steam_appid is not None:
            return steam_appid == cur.get('steam_appid')
        return hint is None or hint == cur.get('hint')

    def request(self, app_name, title, namespace=None, force=False, steam_appid=None, hint=None, rematch=False):
        """Queue a refresh if missing/stale (or forced).
        steam_appid: a match the user picked (always used). hint: a store-catalog guess (verified first).
        rematch: the user asked about this one game, so look for its Steam page again and do it next."""
        with self.lock:
            cur = self.cache.get(app_name) or {}
            force = force or rematch
            if not force:
                if app_name in self.queued or app_name in self.active:
                    return False
                if cur and self._is_fresh(app_name, cur, steam_appid, hint):
                    return False
            if app_name in self.queued:  # replace it: the new request may carry a different match
                for q in (self.first, self.stale):
                    for old in [x for x in q if x['app'] == app_name]:
                        q.remove(old)
            item = {'app': app_name, 'title': title, 'ns': namespace, 'appid': steam_appid, 'hint': hint,
                    'rematch': rematch}
            if rematch:
                self.first.appendleft(item)
            else:
                (self.stale if cur else self.first).append(item)
            self.queued[app_name] = force or not cur
            self.cv.notify()
            return True

    # ------------------------------------------------------------ worker
    def _known_id(self, item):
        """The Steam id if it's already settled, None if the game has to be matched first."""
        if item['appid']:
            return int(item['appid'])
        cur = self.cache.get(item['app']) or {}
        if item['rematch'] or cur.get('manual') or cur.get('hint') != item['hint']:
            return None
        return cur.get('steam_appid')

    def _next_batch(self):
        """Up to BATCH games whose Steam id is known, or one game that needs matching."""
        q = self.first or self.stale
        batch = [q.popleft()]
        if self._known_id(batch[0]):
            rest = []
            while q and len(batch) < BATCH:
                item = q.popleft()
                (batch if self._known_id(item) else rest).append(item)
            q.extendleft(reversed(rest))
        for item in batch:
            self.active[item['app']] = self.queued.pop(item['app'], False)
        return batch

    def _requeue(self, batch):
        for item in reversed(batch):
            if item['app'] in self.active and item['app'] not in self.queued:
                shown = self.active[item['app']]
                (self.first if shown else self.stale).appendleft(item)
                self.queued[item['app']] = shown

    def _worker(self):
        backoff = 0
        while True:
            with self.lock:
                while not (self.first or self.stale) or not self.enabled:
                    self.cv.wait(timeout=30)
                batch = self._next_batch()
            wait = REQUEST_GAP
            try:
                self._process(batch)
                backoff = 0
            except SteamUnreachable as e:
                # offline or rate limited: keep the games and wait, 30 s doubling up to 10 min
                wait = backoff = min(600, backoff * 2 or 30)
                log.info('Steam unreachable (%s), retrying ratings in %ds', e, backoff)
                with self.lock:
                    self._requeue(batch)
            except Exception as e:
                log.warning('Ratings for %s failed: %r', ', '.join(x['app'] for x in batch[:5]), e)
            with self.lock:
                self.active.clear()
            self.on_update()
            time.sleep(wait)

    def _process(self, batch):
        """Fetch and store ratings for a batch. Nothing is stored if Steam can't be reached."""
        lang = self.lang
        with self.lock:
            ids = [self._known_id(x) for x in batch]
        if ids[0]:
            found = fetch_store_items(sorted(set(ids)), lang, self.country)
            matches = [(sid, None, found.get(sid) or {}) for sid in ids]
            # show the new scores now, ProtonDB takes a request per game
            with self.lock:
                for item, (sid, _, data) in zip(batch, matches):
                    cur = self.cache.get(item['app']) or {}
                    if cur.get('steam_appid') == sid:
                        cur.update({k: data[k] for k in ('reviews', 'deck') if data.get(k)})
            self.on_update()
        else:
            matches = [self._match(batch[0], lang)]
        try:
            for item, (sid, score, data) in zip(batch, matches):
                entry = self._entry(item, sid, score, data, lang)
                with self.lock:
                    self.cache[item['app']] = entry
                    self.active.pop(item['app'], None)
        finally:
            with self.lock:
                write_json(paths.RATINGS, self.cache)

    def _match(self, item, lang):
        """(steam id or None, score, store data) for a game that has no settled match yet."""
        hint = int(item['hint']) if item['hint'] else None
        data = {}
        if hint:
            # store catalogs sometimes point at a side listing (e.g. a GOTY page with 2 reviews);
            # if the hinted page is thin, compare it with the best title match and keep the busier one
            data = fetch_store_items([hint], lang, self.country).get(hint) or {}
            total = (data.get('reviews') or {}).get('total') or 0
            if total >= 100:
                return hint, 1.0, data
        match, score = best_match(item['title'], self.country)
        if not match or match['id'] == hint:
            return hint, 1.0 if hint else score, data
        alt = fetch_store_items([match['id']], lang, self.country).get(match['id']) or {}
        if hint and ((alt.get('reviews') or {}).get('total') or 0) <= 5 * max(1, total):
            return hint, 1.0, data
        return match['id'], score, {**alt, 'name': alt.get('name') or match['name']}

    def _entry(self, item, sid, score, data, lang):
        prev = self.get(item['app'])
        if prev.get('steam_appid') != sid:
            prev = {}  # another game's data
        entry = {'v': FORMAT, 'fetched': time.time(), 'manual': bool(item['appid']), 'reviews_lang': lang,
                 'hint': item['hint'], 'match_score': round(prev.get('match_score') or 1.0 if score is None else score, 3),
                 'anticheat': self._anticheat(item['title'], item['ns'], sid)}
        if not sid:
            entry['status'] = 'nomatch'
            return entry
        # a lookup that fails never replaces something we already know
        pdb_ok, pdb = fetch_protondb(sid)
        details_ok, details = True, prev.get('details')
        if not details or item['rematch']:  # genres and release dates hardly ever change
            time.sleep(REQUEST_GAP)
            details_ok, new = fetch_details(sid, self.country)
            details = new or details
        time.sleep(REQUEST_GAP)
        entry.update(steam_appid=sid, steam_name=data.get('name') or prev.get('steam_name') or item['title'],
                     reviews=data.get('reviews') or (prev.get('reviews') if prev.get('reviews_lang') == lang else None),
                     deck=data.get('deck') or prev.get('deck'),
                     protondb=pdb if pdb_ok else prev.get('protondb'), details=details, status='ok')
        if not pdb_ok or not details_ok:
            entry['partial'] = True  # try again tomorrow
        return entry

    # ------------------------------------------------------------ anti-cheat
    def _load_awacy(self):
        cached = read_json(paths.AWACY, None)
        if not cached or time.time() - cached.get('fetched', 0) > 3 * 86400:
            status, data = http_json(AWACY_URL, timeout=40)
            if isinstance(data, list):
                cached = {'fetched': time.time(), 'games': [
                    {'name': g.get('name'), 'status': g.get('status'), 'anticheats': g.get('anticheats') or [],
                     'steam': (g.get('storeIds') or {}).get('steam'),
                     'epic_ns': ((g.get('storeIds') or {}).get('epic') or {}).get('namespace')}
                    for g in data]}
                write_json(paths.AWACY, cached)
        games = (cached or {}).get('games') or []
        idx = {'ns': {}, 'steam': {}, 'name': {}}
        for g in games:
            if g.get('epic_ns'):
                idx['ns'][g['epic_ns']] = g
            if g.get('steam'):
                idx['steam'][str(g['steam'])] = g
            if g.get('name'):
                idx['name'][norm(g['name'])] = g
        self.awacy_index = idx

    def _anticheat(self, title, namespace, steam_appid):
        if self.awacy_index is None:
            try:
                self._load_awacy()
            except Exception as e:
                log.warning('Anti-cheat list unavailable: %r', e)
                self.awacy_index = {'ns': {}, 'steam': {}, 'name': {}}
        idx = self.awacy_index
        g = (namespace and idx['ns'].get(namespace)) or \
            (steam_appid and idx['steam'].get(str(steam_appid))) or \
            idx['name'].get(norm(strip_edition(title))) or idx['name'].get(norm(title))
        if not g:
            return None
        return {'status': g.get('status'), 'anticheats': g.get('anticheats')}
