# -*- coding: utf-8 -*-
"""Zpracování výsledků vyhledávání: řazení podle shody s dotazem, seskupení a odstranění duplicit.

Modul nepoužívá Kodi API, aby šel testovat mimo Kodi.

Server Oneplay hledá velmi volně (dotaz "Ano" najde i "Anaheim Ducks" nebo "Marie Antoinetta"),
proto se výsledky lokálně ohodnotí podle toho, jak dobře odpovídá název, a rozdělí do skupin.
"""
import hashlib
import re
import unicodedata
from datetime import datetime, timedelta
from difflib import SequenceMatcher

# názvy karuselů v odpovědi page.search.display
CAROUSEL_CATALOG = 'Filmy, seriály, pořady a sportovní soutěže'
CAROUSEL_CHANNELS = 'TV kanály'
CAROUSEL_ARCHIVE = 'Z TV programu'
CAROUSEL_UPCOMING = 'Brzo v TV'
CAROUSELS_SPORT = ('Sportovní zápasy a události', 'Nadcházející sportovní zápasy')

STRONG_MATCH = 75  # od tohoto skóre se položka zobrazí mezi nejlepšími výsledky
BEST_LIMIT = 12


def normalize(text):
    """Malá písmena, bez diakritiky, interpunkce nahrazena mezerou"""
    text = unicodedata.normalize('NFKD', text or '')
    text = ''.join(ch for ch in text if not unicodedata.combining(ch)).lower()
    return ' '.join(re.sub(r'[^0-9a-z]+', ' ', text).split())


def _word_match(query_word, title_words):
    """1.0 = slovo názvu začíná slovem dotazu, 0.85 = překlep, 0 = nic"""
    best = 0.0
    for word in title_words:
        if word.startswith(query_word):
            return 1.0
        if len(query_word) >= 4 and len(word) >= 3:
            if SequenceMatcher(None, query_word, word[:len(query_word) + 1]).ratio() >= 0.8:
                best = 0.85
    return best


def match_score(query, title):
    """Skóre 0-100, jak dobře název odpovídá dotazu"""
    q, t = normalize(query), normalize(title)
    if not q or not t:
        return 0
    if q == t:
        return 100
    q_words, t_words = q.split(), t.split()
    matches = [_word_match(w, t_words) for w in q_words]
    if not any(matches):
        return 0
    score = 70 * sum(matches) / len(matches)
    if all(m == 1.0 for m in matches):
        score += 10
    if t.startswith(q):
        score += 15
    elif t_words[0].startswith(q_words[0]):
        score += 8
    score -= min(5, max(0, len(t_words) - len(q_words)))  # kratší název = přesnější shoda
    return max(0, min(99, int(round(score))))


def tile_kind(tile):
    """Typ dlaždice: show, movie, epgitem, channel, team ..."""
    params = tile.get('action', {}).get('params', {})
    return params.get('contentType') or tile.get('tracking', {}).get('type') or ''


def is_available(tile):
    """Dlaždice, kterou umí doplněk zobrazit (bez upsell / nepředplaceného obsahu)"""
    params = tile.get('action', {}).get('params', {})
    if params.get('schema') not in ('ContentPlayApiAction', 'PageContentDisplayApiAction'):
        return False
    if tile.get('tracking', {}).get('upsell', False):
        return False
    if params.get('action', {}).get('call') == 'user.upsell.preview':
        return False
    return tile_kind(tile) not in ('competition', 'team', 'collection')


_DATE_RE = re.compile(r'(\d{1,2})\.(\d{1,2})\.(\d{4})?(?:[\s|]*(\d{1,2}):(\d{2}))?')
_RELATIVE_RE = re.compile(r'(Dnes|Zítra|Včera)[\s|]*(\d{1,2}):(\d{2})', re.IGNORECASE)
_RELATIVE_DAYS = {'dnes': 0, 'zítra': 1, 'včera': -1}


def _label_names(tile):
    """Texty štítků dlaždice: obrázek (kanál, "Vyprší ...", "14.12. 16:45") a fragmenty ("8.12.", "10:30", "1h 05m")"""
    names = [label.get('name', '') for label in tile.get('image', {}).get('labels') or []]
    for fragment in tile.get('additionalFragments') or []:
        names.extend(label.get('name', '') for label in fragment.get('labels') or [])
    return [name for name in names if name]


def channel_label(tile):
    """Název kanálu ze štítků obrázku (přeskočí "Vyprší ...", datum a den v týdnu)"""
    for name in [label.get('name', '') for label in tile.get('image', {}).get('labels') or []]:
        if not name or name.startswith('Vyprší') or _DATE_RE.search(name) or _RELATIVE_RE.search(name):
            continue
        if re.match(r'^(v|ve) ', name):
            continue
        return name
    return ''


def airing_time(tile, now=None):
    """Datum a čas vysílání z dlaždice ("8.12." + "10:30", "7.12. 21:55", "Dnes 23:45"), nebo None"""
    now = now or datetime.now()
    text = ' | '.join(_label_names(tile))
    match = _DATE_RE.search(text)
    if match:
        day, month = int(match.group(1)), int(match.group(2))
        year = int(match.group(3)) if match.group(3) else now.year
        if not match.group(3):  # bez roku: přelom roku (prosinec/leden)
            if month - now.month > 6:
                year -= 1
            elif now.month - month > 6:
                year += 1
        hour, minute = int(match.group(4) or 0), int(match.group(5) or 0)
        try:
            return datetime(year, month, day, hour, minute)
        except ValueError:
            return None
    match = _RELATIVE_RE.search(text)
    if match:
        day = now + timedelta(days=_RELATIVE_DAYS.get(match.group(1).lower(), 0))
        return day.replace(hour=int(match.group(2)), minute=int(match.group(3)), second=0, microsecond=0)
    return None


def expiry_label(tile):
    for name in _label_names(tile):
        if name.startswith('Vyprší'):
            return name
    return ''


def show_id(tile):
    """contentId pořadu, ke kterému dlaždice patří (u vysílání z TV programu je v payloadu pořad + deeplink)"""
    payload = tile.get('action', {}).get('params', {}).get('payload') or {}
    content_id = payload.get('contentId') or ''
    return content_id if content_id.startswith('show.') else None


def dedupe_airings(tiles):
    """Odstraní stejné vysílání na AD kanálu (audiopopis) a jinak duplicitní položky"""
    result, seen = [], {}
    for tile in tiles:
        when = airing_time(tile)
        key = (show_id(tile) or normalize(tile.get('title')), tile.get('subTitle', ''), when)
        is_ad = channel_label(tile).upper().endswith(' AD')
        if key in seen:
            index = seen[key]
            if channel_label(result[index]).upper().endswith(' AD') and not is_ad:
                result[index] = tile  # preferujeme kanál bez audiopopisu
            continue
        seen[key] = len(result)
        result.append(tile)
    return result


def as_playable_airing(tile):
    """Vysílání z TV programu se v původní odpovědi otevírá jako pořad. Pro seznam epizod se
    přepne na přehrání konkrétního vysílání: payload (pořad + deeplink na epgItem) zůstává,
    page.content.display z něj vrátí přehrání daného vysílání."""
    tile = dict(tile)
    action = dict(tile.get('action', {}))
    params = dict(action.get('params', {}))
    params['contentType'] = 'epgitem'
    action['params'] = params
    tile['action'] = action
    return tile


def collect_carousels(data):
    """Vrací {název karuselu: [dlaždice]} z odpovědi page.search.display"""
    carousels = {}
    for block in (data or {}).get('layout', {}).get('blocks', []):
        if block.get('schema') != 'TabBlock':
            continue
        for layout_block in block.get('layout', {}).get('blocks', []):
            for carousel in layout_block.get('carousels', []):
                title = carousel.get('tracking', {}).get('title') or carousel.get('id')
                carousels.setdefault(title, []).extend(carousel.get('tiles', []))
    return carousels


def _rank(tiles, query):
    """Seřadí podle skóre, při shodě zachová pořadí serveru"""
    scored = [(match_score(query, t.get('title', '')), i, t) for i, t in enumerate(tiles)]
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [(score, tile) for score, _, tile in scored]


def build_results(data, query):
    """Rozdělí odpověď vyhledávání do skupin.

    Vrací dict:
      best       [(skóre, dlaždice)] nejlepší shody (pořady, filmy)
      shows      {show_id nebo název: {'title', 'score', 'airings': [dlaždice]}} vysílání z TV programu podle pořadu
      groups     [(klíč, název, [dlaždice])] složky (Pořady, Filmy, ...), jen neprázdné
      suggestions [text]
    """
    carousels = collect_carousels(data)
    catalog = [t for t in carousels.get(CAROUSEL_CATALOG, []) if is_available(t)]
    ranked_catalog = _rank(catalog, query)
    shows_ranked = [(s, t) for s, t in ranked_catalog if tile_kind(t) in ('show', 'podcast')]
    movies_ranked = [(s, t) for s, t in ranked_catalog if tile_kind(t) not in ('show', 'podcast')]

    # vysílání z TV programu seskupená podle pořadu, nejnovější první
    archive = dedupe_airings([t for t in carousels.get(CAROUSEL_ARCHIVE, []) if is_available(t)])
    archive.sort(key=lambda t: airing_time(t) or datetime.min, reverse=True)
    shows = {}
    for tile in archive:
        key = show_id(tile) or normalize(tile.get('title'))
        group = shows.setdefault(key, {'title': tile.get('title', ''), 'score': match_score(query, tile.get('title', '')), 'airings': []})
        group['airings'].append(as_playable_airing(tile))

    best = [(s, t) for s, t in ranked_catalog if s >= STRONG_MATCH][:BEST_LIMIT]
    if not best:  # nic přesného (např. překlep): aspoň pár nejlepších
        best = [(s, t) for s, t in ranked_catalog if s > 0][:5]

    upcoming = dedupe_airings([t for t in carousels.get(CAROUSEL_UPCOMING, []) if is_available(t)])
    upcoming.sort(key=lambda t: airing_time(t) or datetime.max)
    sport = []
    for name in CAROUSELS_SPORT:
        sport.extend(t for t in carousels.get(name, []) if is_available(t))
    sport = [t for score, t in _rank(dedupe_airings(sport), query) if score > 0]  # server vrací i nesouvisející zápasy
    channels = [t for _, t in _rank([t for t in carousels.get(CAROUSEL_CHANNELS, []) if is_available(t)], query)]

    groups = [
        ('shows', 'Pořady', [t for _, t in shows_ranked]),
        ('movies', 'Filmy', [t for _, t in movies_ranked]),
        ('archive', 'Z TV programu', archive),
        ('upcoming', 'Brzo v TV', upcoming),
        ('channels', 'TV kanály', channels),
        ('sport', 'Sport', sport),
    ]
    groups = [g for g in groups if g[2]]
    return {
        'best': best,
        'shows': shows,
        'groups': groups,
        'suggestions': [s for s in (data or {}).get('suggestions', []) if normalize(s) != normalize(query)],
    }


# --- epizody pořadu: sloučení opakovaných vysílání ---

def is_playable_airing(tile):
    return tile.get('action', {}).get('call') == 'content.play'


def is_navigation(tile):
    """Odkaz na jiný pořad (např. blok Podobné), ne vysílání"""
    return tile.get('action', {}).get('call') == 'page.content.display'


def episode_key(tile):
    """Co identifikuje epizodu napříč kanály a reprízami: "Díl 7, 10. série", jinak popis dílu"""
    subtitle = tile.get('subTitle') or ''
    if re.search(r'\d', subtitle):
        return 'sub:' + normalize(subtitle)
    description = normalize(tile.get('description'))
    if len(description) >= 15:
        return 'desc:' + hashlib.sha1(description.encode('utf-8')).hexdigest()[:12]
    return None


def episode_name(tile):
    """Název epizody: podtitul, jinak první věta popisu (např. "Restaurace Kotelna - Praha, Zahradní město")"""
    subtitle = tile.get('subTitle') or ''
    if subtitle:
        return subtitle
    description = (tile.get('description') or '').strip()
    # konec věty = tečka za slovem delším než 2 znaky ("sv. Filipa" větu neukončí)
    match = re.search(r'\b\w{3,}[.!?](?=\s+[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ])', description)
    name = description[:match.end() - 1] if match else description
    if len(name) > 80:
        name = name[:77].rsplit(' ', 1)[0] + '...'
    return name or tile.get('title', '')


def merge_episodes(tiles, now=None):
    """Sloučí vysílání stejné epizody (různé kanály, reprízy).

    Vrací seznam epizod {'key', 'name', 'description', 'image', 'past': [dlaždice], 'upcoming': [dlaždice]},
    nejdřív epizody v archivu (podle posledního vysílání, nejnovější první), pak jen budoucí.
    """
    episodes = {}
    for index, tile in enumerate(tiles):
        if is_navigation(tile):
            continue
        key = episode_key(tile) or f'tile:{index}'
        episode = episodes.get(key)
        if episode is None:
            episode = episodes[key] = {'key': key, 'name': episode_name(tile), 'description': tile.get('description', ''),
                                       'image': tile.get('image', {}).get('image', ''), 'past': [], 'upcoming': []}
        (episode['past'] if is_playable_airing(tile) else episode['upcoming']).append(tile)
    for episode in episodes.values():
        episode['past'] = dedupe_airings(episode['past'])
        episode['upcoming'] = dedupe_airings(episode['upcoming'])
        episode['past'].sort(key=lambda t: airing_time(t, now) or datetime.min, reverse=True)
        episode['upcoming'].sort(key=lambda t: airing_time(t, now) or datetime.max)
    archived = [e for e in episodes.values() if e['past']]
    archived.sort(key=lambda e: airing_time(e['past'][0], now) or datetime.min, reverse=True)
    upcoming = [e for e in episodes.values() if not e['past']]
    upcoming.sort(key=lambda e: airing_time(e['upcoming'][0], now) or datetime.max)
    return archived + upcoming


def format_airing(tile, now=None):
    """"7.12. 23:35 Prima HD" """
    when = airing_time(tile, now)
    text = f"{when.day}.{when.month}. {when.hour:02d}:{when.minute:02d}" if when else ''
    return ' '.join(x for x in (text, channel_label(tile)) if x)
