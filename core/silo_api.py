"""
Silo API integration for PlexCache (https://siloserver.org).
Optional OnDeck and watchlist source next to Plex: what every Silo profile is
in the middle of, the next episodes, its watchlist and (optionally) favorites,
plus active sessions.

Silo has no endpoint that returns another profile's Continue Watching, so it is
derived from the administrator playback history, which covers all accounts and
profiles. Titles marked watched by hand are not in that history.
"""

import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, Iterable, List, Optional, Tuple

import requests

from core.jellyfin_api import ActiveSessions, WatchlistItem
from core.plex_api import OnDeckItem, PlexManager
from core.server_paths import ServerPathMapper


REQUEST_TIMEOUT = 30
PAGE_SIZE = 200
# Smaller maximum on the catalog of a profile
LIST_PAGE_SIZE = 100
# Silo accepts 200 ids per request, fewer keep the URL short
CONTENT_IDS_PER_REQUEST = 50
# Shorter plays are misclicks, not something to continue
MIN_RESUME_SECONDS = 60
MS_PER_MINUTE = 60_000


class SiloManager:
    """Fetches OnDeck-equivalent media from a Silo server via an administrator's API key.

    OnDeck and sessions only need the scopes admin:monitor:read, admin:catalog:paths and
    catalog:read. No scope covers the lists of other profiles, they need an unscoped key.
    """

    def __init__(self, url: str, api_key: str, path_mappings: Optional[Dict[str, str]] = None,
                 skip_users: Optional[List[str]] = None, watchlist: bool = True, favorites: bool = False,
                 session: Optional[Any] = None):
        self.url = url.rstrip('/')
        self.paths = ServerPathMapper('SILO', 'silo_path_mappings', path_mappings)
        self.skip_users = set(skip_users or [])
        # Lists that count as a watchlist, by their name in Silo's API
        self.lists = [name for name, on in (('watchlist', watchlist), ('favorites', favorites)) if on]
        self.session = session or requests.Session()
        self.session.headers['Authorization'] = f'Bearer {api_key}'
        self._ondeck_data_complete = True
        self._watchlist_data_complete = True
        self._profile_id: Optional[str] = None
        self._seasons: Dict[str, List[int]] = {}
        self._episodes: Dict[Tuple[str, int], List[Dict[str, Any]]] = {}

    def is_ondeck_data_complete(self) -> bool:
        return self._ondeck_data_complete

    def is_watchlist_data_complete(self) -> bool:
        return self._watchlist_data_complete

    def _get(self, path: str, headers: Optional[Dict[str, str]] = None, **params) -> Any:
        response = self.session.get(f"{self.url}/api/v2{path}", params=params, headers=headers,
                                    timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        return response.json()

    def _get_all(self, path: str, limit: int = PAGE_SIZE, **params) -> List[Dict[str, Any]]:
        """All items of a paginated list."""
        items: List[Dict[str, Any]] = []
        cursor = None
        while True:
            page = self._get(path, limit=limit, **params, **({'cursor': cursor} if cursor else {}))
            items.extend(page.get('items') or [])
            info = page.get('page') or {}
            cursor = info.get('next_cursor')
            if not info.get('has_more') or not cursor:
                return items

    def get_on_deck_media(self, days_to_monitor: int, number_episodes: int,
                          prefetch_minimum_minutes: int = 0) -> List[OnDeckItem]:
        """Unfinished movies and episodes, and the next N episodes, for every profile.

        Any failure marks the data incomplete, so move-back is skipped instead of
        evicting media a Silo user is still watching.
        """
        self._ondeck_data_complete = True
        cutoff = datetime.now(timezone.utc) - timedelta(days=days_to_monitor)
        try:
            history = self._get_all('/admin/playback-history', ended_after=cutoff.strftime('%Y-%m-%dT%H:%M:%SZ'))
            catalog = self._catalog_items(row['media_item_id'] for row in history if self._counts(row))
        except Exception as e:
            logging.error(f"[SILO] Failed to fetch playback history: {type(e).__name__}: {e}")
            self._ondeck_data_complete = False
            return []

        # (username, item, is_current_ondeck), paths are looked up in one go at the end
        wanted: List[Tuple[str, Dict[str, Any], bool]] = []
        for username, play, item in self._latest_plays(history, catalog):
            # One failing title must not drop what was already collected
            try:
                if item.get('type') == 'episode':
                    wanted.extend(self._episode_ondeck(username, play, item, number_episodes,
                                                       prefetch_minimum_minutes))
                elif item.get('type') == 'movie' and not play.get('completed'):
                    wanted.append((username, item, True))
            except Exception as e:
                logging.error(f"[SILO] [USER:{username}] Failed to process '{item.get('series_title') or item.get('title')}': "
                              f"{type(e).__name__}: {e}")
                self._ondeck_data_complete = False

        try:
            catalog.update(self._catalog_items(i['content_id'] for _, i, _ in wanted if i['content_id'] not in catalog))
        except Exception as e:
            logging.error(f"[SILO] Failed to look up next episodes: {type(e).__name__}: {e}")
            self._ondeck_data_complete = False

        on_deck_files: List[OnDeckItem] = []
        for username, item, is_current in wanted:
            for path in self._item_paths(catalog.get(item['content_id'], {})):
                logging.debug(f"[SILO] [USER:{username}] OnDeck found: {path}")
                on_deck_files.append(OnDeckItem(file_path=path, username=username, episode_info=_episode_info(item),
                                                is_current_ondeck=is_current, source='silo'))
        return on_deck_files

    def get_watchlist_media(self, episodes_per_show: int) -> List[WatchlistItem]:
        """Unwatched movies and the first unwatched episodes of series on every profile's lists.

        The per-profile catalog doesn't tell when a title was listed, so watchlisted_at is
        None and the watchlist tracker counts retention from the first run that sees it.
        """
        self._watchlist_data_complete = True
        if not self.lists:
            return []
        try:
            profiles = self._profiles_to_fetch()
        except Exception as e:
            logging.error(f"[SILO] Failed to list users: {type(e).__name__}: {e}")
            self._watchlist_data_complete = False
            return []

        wanted: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for username, profile_path in profiles:
            for name in self.lists:
                try:
                    titles = self._get_all(f'{profile_path}/catalog', limit=LIST_PAGE_SIZE, source=name)
                except Exception as e:
                    logging.error(f"[SILO] [USER:{username}] Failed to fetch {name} (needs an API key without "
                                  f"scopes): {type(e).__name__}: {e}")
                    self._watchlist_data_complete = False
                    continue
                for title in titles:
                    # One failing title must not drop the profile's other ones
                    try:
                        for item in self._unwatched(profile_path, title, episodes_per_show):
                            wanted.setdefault((username, item['content_id']), item)
                    except Exception as e:
                        logging.error(f"[SILO] [USER:{username}] Failed to process '{title.get('title')}' from "
                                      f"{name}: {type(e).__name__}: {e}")
                        self._watchlist_data_complete = False

        try:
            catalog = self._catalog_items(content_id for _, content_id in wanted)
        except Exception as e:
            logging.error(f"[SILO] Failed to look up watchlist files: {type(e).__name__}: {e}")
            self._watchlist_data_complete = False
            return []
        result: List[WatchlistItem] = []
        for (username, content_id), item in wanted.items():
            episode_info = _episode_info(item)
            for path in self._item_paths(catalog.get(content_id, {})):
                logging.debug(f"[SILO] [USER:{username}] Watchlist found: {path}")
                result.append((path, username, None, episode_info, None, 'episode' if episode_info else 'movie'))
        return result

    def _profiles_to_fetch(self) -> List[Tuple[str, str]]:
        """(display name, API path) of every profile on enabled accounts, minus skip_users."""
        result = []
        for user in self._get_all('/admin/users'):
            if not user.get('enabled', True) or user.get('username') in self.skip_users:
                continue
            for profile in self._get(f"/admin/users/{user['id']}/profiles").get('items') or []:
                if profile.get('name') not in self.skip_users:
                    result.append((profile.get('name') or user['username'],
                                   f"/admin/users/{user['id']}/profiles/{profile['id']}"))
        return result

    def _unwatched(self, profile_path: str, title: Dict[str, Any], episodes_per_show: int) -> List[Dict[str, Any]]:
        """What is left to watch of a listed title: the title itself, or the next N episodes of a series."""
        if (title.get('user_state') or {}).get('played'):
            return []
        if title.get('type') in ('movie', 'episode'):
            return [title]
        if title.get('type') != 'series' or episodes_per_show <= 0:
            return []
        # Silo's own answer to "which episode does this profile play next"
        content_id = self._get(f"{profile_path}/catalog/items/{title['content_id']}").get('play_content_id')
        first = self._catalog_items([content_id]).get(content_id) if content_id else None
        if not first or first.get('type') != 'episode':
            return []
        if first.get('season_number') is None or first.get('episode_number') is None:
            return [first]
        return [first] + self._next_episodes(first, first['season_number'], first['episode_number'],
                                             episodes_per_show - 1, 0)

    def _counts(self, play: Dict[str, Any]) -> bool:
        """False for plays without a title or account, misclicks and skipped users."""
        if not play.get('media_item_id') or not play.get('username'):
            return False
        if play['username'] in self.skip_users or play.get('profile_name') in self.skip_users:
            return False
        return bool(play.get('completed')) or (play.get('end_position_seconds') or 0) >= MIN_RESUME_SECONDS

    def _latest_plays(self, history: List[Dict[str, Any]], catalog: Dict[str, Dict[str, Any]]
                      ) -> List[Tuple[str, Dict[str, Any], Dict[str, Any]]]:
        """The latest play per profile and movie or series, as (username, play, catalog item)."""
        latest: Dict[Tuple[Any, Any, str], Tuple[str, Dict[str, Any], Dict[str, Any]]] = {}
        # Newest first from the server
        for play in history:
            if not self._counts(play):
                continue
            item = catalog.get(play['media_item_id'])
            if not item:
                continue  # no longer in the library
            title = item.get('series_id') or item['content_id']
            username = play.get('profile_name') or play['username']
            latest.setdefault((play.get('user_id'), play.get('profile_id'), title), (username, play, item))
        return list(latest.values())

    def _episode_ondeck(self, username: str, play: Dict[str, Any], item: Dict[str, Any], number_episodes: int,
                        prefetch_minimum_minutes: int) -> List[Tuple[str, Dict[str, Any], bool]]:
        """The episode to watch now (the unfinished one, or the one after a finished one) and the next N."""
        season, episode = item.get('season_number'), item.get('episode_number')
        if season is None or episode is None or not item.get('series_id'):
            logging.warning(f"[SILO] Skipping next episode fetch for '{item.get('series_title')}' - missing index data")
            return [] if play.get('completed') else [(username, item, True)]

        current = item
        if play.get('completed'):
            upcoming = self._next_episodes(item, season, episode, 1, 0)
            if not upcoming:
                return []  # finished the last available episode
            current = upcoming[0]
            season, episode = current['season_number'], current['episode_number']
        following = self._next_episodes(item, season, episode, number_episodes, prefetch_minimum_minutes)
        return [(username, current, True)] + [(username, e, False) for e in following]

    def _next_episodes(self, item: Dict[str, Any], season: int, episode: int, number_episodes: int,
                       prefetch_minimum_minutes: int) -> List[Dict[str, Any]]:
        """Episodes after the given one, loading only as many seasons as needed."""
        candidates: List[SimpleNamespace] = []
        result: List[SimpleNamespace] = []
        for number in self._season_numbers(item['series_id']):
            if number < season:
                continue
            for e in self._season_episodes(item['series_id'], number):
                if (number, e.get('episode_number') or 0) <= (season, episode):
                    continue
                entry = {'content_id': e['content_id'], 'series_title': item.get('series_title'),
                         'season_number': number, 'episode_number': e.get('episode_number')}
                # Shaped like plexapi episodes to share the prefetch logic
                candidates.append(SimpleNamespace(parentIndex=number, index=e.get('episode_number'),
                                                  title=e.get('title'), grandparentTitle=item.get('series_title'),
                                                  duration=(e.get('runtime') or 0) * MS_PER_MINUTE, item=entry))
            result = PlexManager._get_next_episodes(candidates, season, episode, number_episodes,
                                                    prefetch_minimum_minutes=prefetch_minimum_minutes)
            if len(result) < len(candidates):
                break  # target met before running out of episodes
        return [e.item for e in result]

    def _profile_headers(self) -> Dict[str, str]:
        """Browsing a series needs a profile; the key owner's primary one is used."""
        if self._profile_id is None:
            profiles = self._get('/profiles').get('items') or []
            primary = next((p for p in profiles if p.get('is_primary')), profiles[0] if profiles else None)
            if primary is None:
                raise ValueError("the API key's account has no profile")
            self._profile_id = primary['id']
        return {'X-Profile-Id': self._profile_id}

    def _season_numbers(self, series_id: str) -> List[int]:
        if series_id not in self._seasons:
            seasons = self._get(f'/catalog/series/{series_id}/seasons', headers=self._profile_headers())
            self._seasons[series_id] = sorted(s['season_number'] for s in seasons.get('items') or [])
        return self._seasons[series_id]

    def _season_episodes(self, series_id: str, season: int) -> List[Dict[str, Any]]:
        key = (series_id, season)
        if key not in self._episodes:
            episodes = self._get(f'/catalog/series/{series_id}/seasons/{season}/episodes',
                                 headers=self._profile_headers())
            self._episodes[key] = sorted(episodes.get('items') or [], key=lambda e: e.get('episode_number') or 0)
        return self._episodes[key]

    def _catalog_items(self, content_ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        """Catalog entries with file paths by content id. Titles no longer in a library are missing."""
        ids = list(dict.fromkeys(content_ids))
        items: Dict[str, Dict[str, Any]] = {}
        for start in range(0, len(ids), CONTENT_IDS_PER_REQUEST):
            for item in self._get_all('/admin/catalog/items', include_file_paths='true',
                                      content_ids=ids[start:start + CONTENT_IDS_PER_REQUEST]):
                items[item['content_id']] = item
        return items

    def _item_paths(self, item: Dict[str, Any]) -> List[str]:
        """Plex-space paths of all versions of an item."""
        return self.paths.to_plex_paths(v['file_path'] for v in item.get('versions') or [] if v.get('file_path'))

    def get_active_sessions(self) -> ActiveSessions:
        """Everything currently playing on Silo, with Plex-space paths where a mapping exists."""
        count = 0
        paths: List[str] = []
        try:
            sessions = self._get_all('/admin/sessions')
            count = len(sessions)
            for session in sessions:
                logging.debug(f"[SILO] Active session detected, skipping: "
                              f"{session.get('series_title') or session.get('media_title')}")
            for item in self._catalog_items(s['media_item_id'] for s in sessions if s.get('media_item_id')).values():
                paths.extend(self._item_paths(item))
        except Exception as e:
            logging.warning(f"[SILO] Failed to fetch active sessions: {type(e).__name__}: {e}")
        return ActiveSessions(count, paths)


def _episode_info(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if item.get('season_number') is None or item.get('episode_number') is None:
        return None
    return {'show': item.get('series_title'), 'season': item['season_number'], 'episode': item['episode_number']}
