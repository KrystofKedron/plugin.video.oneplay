# -*- coding: utf-8 -*-
import sys
import os
import xbmc
import xbmcgui
import xbmcplugin
import xbmcaddon
import json
import time
try:
    from xbmcvfs import translatePath
except ImportError:
    from xbmc import translatePath
    
from urllib.parse import quote  

from resources.lib.utils import get_url, plugin_id, display_message, get_color, get_label_color
from resources.lib.categories import page_search_display_legacy, parse_tiles
from resources.lib.epg import get_item_detail, epg_listitem
from resources.lib.search_results import build_results, show_id, tile_kind, merge_episodes, format_airing, expiry_label, STRONG_MATCH
from resources.lib.session import Session
from resources.lib.api import API

SEARCH_CACHE_TTL = 10 * 60  # odpověď vyhledávání se použije znovu (návrat zpět, otevření složky) bez dalšího volání API
SEARCH_CACHE_SIZE = 5
SHOW_MAX_PAGES = 6  # max. počet stránek (po 12 vysíláních) při načítání epizod pořadu

_handle = int(sys.argv[1])

def list_search(label):
    """Vypíše menu pro vyhledávání včetně historie"""
    xbmcplugin.setPluginCategory(_handle, label)
    list_item = xbmcgui.ListItem(label='Nové hledání')
    url = get_url(action='program_search', query='-----', label=f"{label} / Nové hledání")
    xbmcplugin.addDirectoryItem(_handle, url, list_item, True)
    for item in load_search_history():
        list_item = xbmcgui.ListItem(label=item)
        url = get_url(action='program_search', query=item, label=f"{label} / {item}")
        list_item.addContextMenuItems([('Smazat', f"RunPlugin(plugin://{plugin_id}?action=delete_search&query={quote(item)})")])
        xbmcplugin.addDirectoryItem(_handle, url, list_item, True)
    xbmcplugin.endOfDirectory(_handle, cacheToDisc=False)

def program_search(query, label):
    """Samotné vyhledávání"""
    xbmcplugin.setPluginCategory(_handle, label)
    xbmcplugin.setContent(_handle, 'movies')
    if query == '-----':
        kb = xbmc.Keyboard('', 'Hledat')
        kb.doModal()
        if not kb.isConfirmed() or not kb.getText():
            if kb.isConfirmed(): 
                display_message('Je potřeba zadat vyhledávaný řetězec')
            return
        query = kb.getText()
        save_search_history(query)
    if xbmcaddon.Addon().getSetting('search_grouping') == 'false':
        page_search_display_legacy(query)
    else:
        search_results_display(query, label)

def load_search_history():
    """Načtení historie"""
    filename = _get_history_file()
    if not os.path.exists(filename): return []
    history = []
    try:
        with open(filename, 'r', encoding='utf-8') as f:
            history = [line.strip() for line in f if line.strip()]
    except (UnicodeDecodeError, Exception): # osetreni spatneho enkodovani
        try:
            with open(filename, 'r') as f:
                history = [line.strip() for line in f if line.strip()]
            with open(filename, 'w', encoding='utf-8') as f:
                for item in history: f.write(f"{item}\n")
        except Exception: history = []
    return history    

def save_search_history(query):
    """Uloření historie"""
    history = load_search_history()
    if query in history: history.remove(query)
    history.insert(0, query)
    max_h = int(xbmcaddon.Addon().getSetting('search_history') or 10)
    with open(_get_history_file(), 'w', encoding='utf-8') as f:
        for item in history[:max_h]: f.write(f"{item}\n")

def delete_search(query):
    """Odstranění stringu z historie"""
    history = [item for item in load_search_history() if item != query]
    with open(_get_history_file(), 'w', encoding='utf-8') as f:
        for item in history: f.write(f"{item}\n")
    xbmc.executebuiltin('Container.Refresh')

def _get_history_file():
    """Vrací jméno souboru s historií vyhledávání"""
    addon = xbmcaddon.Addon()
    path = translatePath(addon.getAddonInfo('profile'))
    if not os.path.exists(path): os.makedirs(path)
    return os.path.join(path, 'search_history.txt')

def search_results_display(query, label):
    """Výsledky vyhledávání: nejlepší shody, u pořadů jejich vysílání z TV programu, dál složky podle typu"""
    data = get_search_data(query)
    if data is None:
        return
    results = build_results(data, query)
    if not results['best'] and not results['groups']:
        display_message('Nic nenalezeno', 'info')
        return
    shown = set()
    for _, tile in results['best']:
        _add_tile(query, label, tile, results)
        shown.add(show_id(tile))
    for sid, group in results['shows'].items(): # pořady, které jsou jen v TV programu
        if sid not in shown and group['score'] >= STRONG_MATCH:
            _add_airings_folder(query, label, sid, group)
    for key, name, tiles in results['groups']:
        _add_folder(f"{name} ({len(tiles)})", get_url(action='search_group', query=query, group=key, label=f"{label} / {name}"))
    if results['suggestions']:
        _add_folder(f"Návrhy ({len(results['suggestions'])})", get_url(action='search_group', query=query, group='suggestions', label=f"{label} / Návrhy"))
    xbmcplugin.endOfDirectory(_handle, cacheToDisc=False)

def search_group(query, group, label, show=None, episode=None):
    """Obsah složky z výsledků vyhledávání (data z keše, bez dalšího volání API)"""
    if group == 'noop': # budoucí epizoda, nahrávka je v kontextovém menu
        return
    xbmcplugin.setPluginCategory(_handle, label)
    xbmcplugin.setContent(_handle, 'movies')
    if group in ('show', 'show_upcoming', 'episode') and show and show.startswith('show.'):
        show_episodes_display(query, label, show, group, episode)
        xbmcplugin.endOfDirectory(_handle, cacheToDisc=False)
        return
    data = get_search_data(query)
    if data is None:
        return
    results = build_results(data, query)
    if group == 'suggestions':
        for suggestion in results['suggestions']:
            _add_folder(suggestion, get_url(action='program_search', query=suggestion, label=f"Vyhledávání / {suggestion}"))
    elif group == 'show': # pořad bez contentId (jen v TV programu): vysílání z výsledků vyhledávání
        airings = results['shows'].get(show, {}).get('airings', [])
        parse_tiles(label, {'id': 'search', 'tiles': airings}, 1, download_details=False)
    elif group == 'archive':
        shows = sorted(results['shows'].items(), key=lambda item: -item[1]['score'])
        for sid, show_group in shows:
            _add_airings_folder(query, label, sid, show_group)
    elif group == 'shows':
        for tile in {key: items for key, _, items in results['groups']}.get(group, []):
            _add_tile(query, label, tile, results)
    else:
        tiles = {key: items for key, _, items in results['groups']}.get(group, [])
        parse_tiles(label, {'id': 'search', 'tiles': tiles}, 1, download_details=False)
    xbmcplugin.endOfDirectory(_handle, cacheToDisc=False)

def show_episodes_display(query, label, sid, group, episode_key=None):
    """Epizody pořadu, každá jen jednou bez ohledu na kanál a reprízy.
    group: show = epizody v archivu + složky Brzo v TV a Sezóny, show_upcoming = jen budoucí,
    episode = všechna vysílání jedné epizody"""
    tiles = get_show_tiles(sid)
    episodes = merge_episodes(tiles)
    if group == 'episode':
        for item in episodes:
            if item['key'] == episode_key:
                for tile in item['past']:
                    _add_episode_item(query, label, sid, item, tile, single=True)
        return
    if group == 'show_upcoming':
        for item in episodes:
            if not item['past']:
                _add_upcoming_item(item)
        return
    for item in episodes:
        if item['past']:
            _add_episode_item(query, label, sid, item, item['past'][0])
    upcoming = [item for item in episodes if not item['past']]
    if upcoming:
        _add_folder(f"Brzo v TV ({len(upcoming)})", get_url(action='search_group', query=query, group='show_upcoming', show=sid, label=f"{label} / Brzo v TV"))
    # původní výpis pořadu po sezónách (úplný, pokud má pořad víc vysílání, než se načte)
    _add_folder('Sezóny', get_url(action='list_show', id=json.dumps({'contentId': sid}), label=f"{label} / Sezóny"))

def _add_episode_item(query, label, sid, item, tile, single=False):
    """Přehratelná epizoda. Přehraje se dané vysílání (u sloučené epizody nejnovější)."""
    payload = tile.get('action', {}).get('params', {}).get('payload')
    if not payload:
        return
    if single:
        title, details = format_airing(tile), [expiry_label(tile)]
    else:
        title = item['name']
        count = len(item['past'])
        details = [format_airing(tile) if count == 1 else f"{count}× vysíláno, naposledy {format_airing(tile)}", expiry_label(tile)]
    subtitle = ' | '.join(x for x in details if x)
    image = item['image'].replace('{WIDTH}', '320').replace('{HEIGHT}', '480')
    data = {'title': f"{title}\n{get_label_color(subtitle, get_color())}" if subtitle else title, 'type': 'episode',
            'cover': image, 'poster': image, 'description': item['description']}
    list_item = xbmcgui.ListItem(label=data['title'])
    list_item = epg_listitem(list_item, data, None)
    _set_episode_info(list_item, item)
    list_item.setContentLookup(False)
    list_item.setProperty('IsPlayable', 'true')
    if not single and len(item['past']) > 1:
        other = get_url(action='search_group', query=query, group='episode', show=sid, episode=item['key'], label=f"{label} / {item['name']}")
        list_item.addContextMenuItems([(f"Vybrat vysílání ({len(item['past'])})", f"Container.Update({other})")])
    if single:
        url = get_url(action='play_archive', id=json.dumps(payload), direct=True, mode='start', title=item['name'])
    else:
        # stálá URL epizody: Kodi podle ní ukládá zhlédnutí a místo, kde se skončilo, i když přibudou reprízy
        url = get_url(action='play_episode', show=sid, episode=item['key'])
    xbmcplugin.addDirectoryItem(_handle, url, list_item, False)

def _set_episode_info(list_item, item):
    """Název pořadu a epizody do metadat (skin je zobrazí v informacích o položce)"""
    show_title = item['past'][0].get('title', '') if item['past'] else ''
    try:
        tag = list_item.getVideoInfoTag()
        tag.setTvShowTitle(show_title)
        tag.setOriginalTitle(item['name'])
    except AttributeError: # Kodi < 20
        list_item.setInfo('video', {'tvshowtitle': show_title, 'originaltitle': item['name']})

def play_episode(show, episode):
    """Přehraje epizodu (nejnovější vysílání v archivu) podle stálého klíče epizody"""
    from resources.lib.stream import play_stream
    for item in merge_episodes(get_show_tiles(show)):
        if item['key'] == episode and item['past']:
            payload = item['past'][0].get('action', {}).get('params', {}).get('payload')
            if payload:
                play_stream(json.dumps(payload), 'archive', True)
                return
    display_message('Epizodu už nelze přehrát')

def _add_upcoming_item(item):
    """Budoucí epizoda: nejbližší vysílání, nahrávka z kontextového menu"""
    tile = item['upcoming'][0]
    others = len(item['upcoming']) - 1
    subtitle = format_airing(tile) + (f" (+{others} další)" if others else '')
    image = item['image'].replace('{WIDTH}', '320').replace('{HEIGHT}', '480')
    data = {'title': f"{item['name']}\n{get_label_color(subtitle, get_color())}", 'type': 'episode',
            'cover': image, 'poster': image, 'description': item['description']}
    list_item = epg_listitem(xbmcgui.ListItem(label=data['title']), data, None)
    epg_id = tile.get('tracking', {}).get('id', '')
    if epg_id.startswith('epgitem.'):
        list_item.addContextMenuItems([('Přidat nahrávku', f"RunPlugin(plugin://{plugin_id}?action=add_recording&id={epg_id})")])
    xbmcplugin.addDirectoryItem(_handle, get_url(action='search_group', group='noop'), list_item, False)

def get_show_tiles(sid):
    """Všechna vysílání/epizody pořadu (všechny sezóny, max. SHOW_MAX_PAGES stránek), s keší"""
    cached = _cache_get('show_cache.json', sid)
    if cached is not None:
        return cached
    api, session = API(), Session()
    data = api.page_content_display(post={'payload': {'contentId': sid}}, session=session)
    tiles, pages = [], 0
    if data.get('seasons'):
        for season in data['seasons']:
            position = 1
            while pages < SHOW_MAX_PAGES:
                payload = {'carouselId': season['carouselId'], 'criteria': {'filterCriterias': season['criteria'], 'sortOption': 'DESC'}, 'paging': {'count': 12, 'position': position}}
                carousel = api.carousel_display({'payload': payload}, session)
                pages += 1
                if not isinstance(carousel, dict):
                    break
                tiles.extend(carousel.get('tiles') or [])
                if not (carousel.get('paging') or {}).get('next'):
                    break
                position += 12
    else:
        tiles = data.get('episodes') or []
    _cache_put('show_cache.json', sid, tiles)
    return tiles

def _cache_get(filename, key):
    now = time.time()
    for entry in _load_cache(filename):
        if entry.get('key') == key and now - entry.get('ts', 0) < SEARCH_CACHE_TTL:
            return entry.get('data')
    return None

def _cache_put(filename, key, data):
    now = time.time()
    cache = [e for e in _load_cache(filename) if e.get('key') != key and now - e.get('ts', 0) < SEARCH_CACHE_TTL]
    cache.insert(0, {'key': key, 'ts': now, 'data': data})
    try:
        with open(_cache_file(filename), 'w', encoding='utf-8') as f:
            json.dump(cache[:SEARCH_CACHE_SIZE], f)
    except (IOError, OSError, TypeError, ValueError):
        pass

def _load_cache(filename):
    try:
        with open(_cache_file(filename), 'r', encoding='utf-8') as f:
            cache = json.load(f)
        return cache if isinstance(cache, list) else []
    except (IOError, OSError, ValueError):
        return []

def _cache_file(filename):
    return os.path.join(os.path.dirname(_get_history_file()), filename)

def _add_folder(title, url, image=None):
    list_item = xbmcgui.ListItem(label=title)
    if image:
        list_item.setArt({'thumb': image, 'icon': image})
    xbmcplugin.addDirectoryItem(_handle, url, list_item, True)

def _add_tile(query, label, tile, results):
    """Dlaždice výsledku. Pořad otevře seznam epizod se sloučenými reprízami (show_episodes_display),
    ostatní dlaždice zobrazí parse_tiles."""
    sid = show_id(tile)
    if tile_kind(tile) not in ('show', 'podcast') or not sid:
        parse_tiles(label, {'id': 'search', 'tiles': [tile]}, 1, download_details=False)
        return
    payload = tile.get('action', {}).get('params', {}).get('payload') or {'contentId': sid}
    data = get_item_detail(payload, item=tile, download_data=False)
    list_item = xbmcgui.ListItem(label=data.get('title', tile.get('title')))
    list_item = epg_listitem(list_item, data, None)
    list_item.addContextMenuItems([('Přidat do oblíbených Oneplay', f"RunPlugin(plugin://{plugin_id}?action=add_favourite&type=show&id={sid}&image={data.get('cover')}&title={tile.get('title')})")])
    url = get_url(action='search_group', query=query, group='show', show=sid, label=f"{label} / {tile.get('title')}")
    xbmcplugin.addDirectoryItem(_handle, url, list_item, True)

def _add_airings_folder(query, label, sid, group):
    """Pořad, který je jen v TV programu (není v katalogu): vysílání + sezóny"""
    image = group['airings'][0].get('image', {}).get('image', '').replace('{WIDTH}', '320').replace('{HEIGHT}', '480') or None
    _add_folder(group['title'], get_url(action='search_group', query=query, group='show', show=sid, label=f"{label} / {group['title']}"), image)

def get_search_data(query):
    """Odpověď vyhledávání z keše, nebo z API (a uloží ji do keše)"""
    data = _cache_get('search_cache.json', query)
    if data is not None:
        return data
    data = API().page_search_display(query, Session())
    if not data or 'blocks' not in (data.get('layout') or {}):
        display_message('Nic nenalezeno', 'info')
        return None
    _cache_put('search_cache.json', query, data)
    return data
