"""Tests for the optional Silo OnDeck source (core/silo_api.py)."""

import json
import os
import re
import sys
from unittest.mock import MagicMock

import pytest

sys.modules['fcntl'] = MagicMock()
for _mod in [
    'apscheduler', 'apscheduler.schedulers',
    'apscheduler.schedulers.background', 'apscheduler.triggers',
    'apscheduler.triggers.cron', 'apscheduler.triggers.interval',
    'plexapi', 'plexapi.server', 'plexapi.video', 'plexapi.myplex',
    'plexapi.library', 'plexapi.exceptions', 'requests',
]:
    sys.modules.setdefault(_mod, MagicMock())

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.app import PlexCacheApp
from core.config import ConfigManager
from core.jellyfin_api import ActiveSessions
from core.silo_api import SiloManager


MAPPINGS = {"/media/en/": "/data/", "/media/de/": "/data/"}
HISTORY = '/admin/playback-history'
CATALOG = '/admin/catalog/items'
# Two seasons with three episodes each
SEASONS = {1: 3, 2: 3}


def _play(item_id, completed=False, position=600, profile="roger", user="roger.s", user_id="3"):
    return {"media_item_id": item_id, "completed": completed, "end_position_seconds": position,
            "user_id": user_id, "username": user, "profile_id": f"p-{profile}", "profile_name": profile}


def _catalog_item(content_id):
    if content_id.startswith('movie'):
        return {"content_id": content_id, "type": "movie", "title": content_id,
                "versions": [{"file_path": f"/media/{lang}/Movies/{content_id}.mkv"} for lang in ("en", "de")]}
    series, season, episode = re.match(r'(\w+)-(\d+)-(\d+)$', content_id).groups()
    return {"content_id": content_id, "type": "episode", "title": content_id, "series_id": series,
            "series_title": "Show", "season_number": int(season), "episode_number": int(episode),
            "versions": [{"file_path": f"/media/{lang}/TV/{content_id}.mkv"} for lang in ("en", "de")]}


class FakeSilo:
    """Answers like Silo's API v2; paths listed in `broken` raise."""

    def __init__(self, history=(), sessions=(), missing=(), broken=(), page_size=200, lists=None):
        self.history, self.sessions = list(history), list(sessions)
        self.missing, self.broken, self.page_size = missing, broken, page_size
        self.headers, self.calls = {}, []
        # {(profile, list name): [titles]}
        self.lists = lists or {}

    def get(self, url, params=None, headers=None, timeout=None):
        path = url.split("http://silo/api/v2", 1)[1]
        self.calls.append((path, params, headers))
        if any(path.startswith(b) for b in self.broken):
            raise ConnectionError("down")
        response = MagicMock()
        response.json.return_value = self._answer(path, params, headers)
        return response

    def _page(self, items, params):
        start = int(params.get('cursor') or 0)
        end = start + self.page_size
        more = end < len(items)
        return {"items": items[start:end], "page": {"has_more": more, **({"next_cursor": str(end)} if more else {})}}

    def _answer(self, path, params, headers):
        if path == HISTORY:
            return self._page(self.history, params)
        if path == '/admin/sessions':
            return self._page(self.sessions, params)
        if path == CATALOG:
            assert params['include_file_paths'] == 'true'
            return self._page([_catalog_item(i) for i in params['content_ids'] if i not in self.missing], params)
        if path == '/profiles':
            return {"items": [{"id": "kid", "is_primary": False}, {"id": "main", "is_primary": True}]}
        if path == '/admin/users':
            return self._page([{"id": "3", "username": "roger.s", "enabled": True},
                               {"id": "4", "username": "old", "enabled": False}], params)
        if path == '/admin/users/3/profiles':
            return {"items": [{"id": "roger", "name": "roger"}, {"id": "kid", "name": "kid"}]}
        match = re.match(r'/admin/users/3/profiles/(\w+)/catalog(?:/items/(\w+))?$', path)
        if match and match.group(2):
            return {"play_content_id": f"{match.group(2)}-1-3"}
        if match:
            assert params['limit'] <= 100
            return self._page(self.lists.get((match.group(1), params['source']), []), params)
        assert headers == {'X-Profile-Id': 'main'}
        match = re.match(r'/catalog/series/(\w+)/seasons(?:/(\d+)/episodes)?$', path)
        if match.group(2) is None:
            return {"items": [{"season_number": s} for s in SEASONS]}
        season = int(match.group(2))
        return {"items": [{"content_id": f"{match.group(1)}-{season}-{e}", "episode_number": e, "runtime": 30,
                           "title": f"Ep {e}"} for e in range(1, SEASONS[season] + 1)]}


def _manager(silo, **kwargs):
    kwargs.setdefault('path_mappings', MAPPINGS)
    return SiloManager("http://silo/", "sa_key", session=silo, **kwargs)


def _ondeck(silo, number_episodes=2, minutes=0, **kwargs):
    manager = _manager(silo, **kwargs)
    items = manager.get_on_deck_media(30, number_episodes, minutes)
    return manager, [(os.path.basename(i.file_path)[:-4], i.is_current_ondeck) for i in items]


class TestOnDeck:
    def test_unfinished_episode_and_the_next_ones(self):
        manager, items = _ondeck(FakeSilo([_play('show-1-1')]))
        assert items == [('show-1-1', True), ('show-1-2', False), ('show-1-3', False)]
        assert manager.is_ondeck_data_complete()

    def test_finished_episode_moves_on_and_crosses_seasons(self):
        _, items = _ondeck(FakeSilo([_play('show-1-2', completed=True)]))
        assert items == [('show-1-3', True), ('show-2-1', False), ('show-2-2', False)]

    def test_finished_last_episode_leaves_nothing(self):
        manager, items = _ondeck(FakeSilo([_play('show-2-3', completed=True)]))
        assert items == []
        assert manager.is_ondeck_data_complete()

    def test_only_the_latest_play_of_a_series_counts(self):
        _, items = _ondeck(FakeSilo([_play('show-2-1'), _play('show-1-1')]), number_episodes=1)
        assert items == [('show-2-1', True), ('show-2-2', False)]

    def test_movies_only_while_unfinished(self):
        _, items = _ondeck(FakeSilo([_play('movie1'), _play('movie2', completed=True), _play('movie2')]))
        assert items == [('movie1', True)]

    def test_misclick_does_not_hide_the_real_play(self):
        _, items = _ondeck(FakeSilo([_play('movie1', position=5), _play('show-2-1', position=5), _play('show-1-1')]),
                           number_episodes=0)
        assert items == [('show-1-1', True)]

    def test_profiles_are_independent(self):
        _, items = _ondeck(FakeSilo([_play('show-1-1'), _play('show-2-1', profile='kid')]), number_episodes=0)
        assert items == [('show-1-1', True), ('show-2-1', True)]

    @pytest.mark.parametrize("skip", ["kid", "family"])
    def test_skip_by_profile_or_account(self, skip):
        silo = FakeSilo([_play('movie1', profile='kid', user='family'), _play('movie2')])
        assert _ondeck(silo, skip_users=[skip])[1] == [('movie2', True)]

    def test_deleted_accounts_and_removed_titles_are_ignored(self):
        silo = FakeSilo([_play('movie1', user=''), _play('movie2')], missing=['movie2'])
        manager, items = _ondeck(silo)
        assert items == []
        assert manager.is_ondeck_data_complete()

    def test_runtime_target_adds_episodes(self):
        # 30 minute episodes: 100 minutes need four, across the season break
        _, items = _ondeck(FakeSilo([_play('show-1-1')]), number_episodes=1, minutes=100)
        assert [i for i, _ in items] == ['show-1-1', 'show-1-2', 'show-1-3', 'show-2-1', 'show-2-2']

    def test_later_seasons_are_only_loaded_when_needed(self):
        silo = FakeSilo([_play('show-1-1')])
        _ondeck(silo, number_episodes=1)
        assert not any(path.endswith('/seasons/2/episodes') for path, _, _ in silo.calls)

    def test_item_metadata_and_one_path_per_file(self):
        items = _manager(FakeSilo([_play('show-1-1')])).get_on_deck_media(30, 0)
        assert [(i.file_path, i.username, i.source) for i in items] == [('/data/TV/show-1-1.mkv', 'roger', 'silo')]
        assert items[0].episode_info == {'show': 'Show', 'season': 1, 'episode': 1}

    def test_all_pages_are_read(self):
        silo = FakeSilo([_play(f'movie{i}') for i in range(130)], page_size=20)
        assert len(_ondeck(silo)[1]) == 130


class TestIncompleteData:
    @pytest.mark.parametrize("broken", [HISTORY, CATALOG])
    def test_no_answer_means_incomplete(self, broken):
        manager, items = _ondeck(FakeSilo([_play('movie1')], broken=[broken]))
        assert items == []
        assert not manager.is_ondeck_data_complete()

    def test_one_failing_series_keeps_the_rest(self):
        manager, items = _ondeck(FakeSilo([_play('show-1-1'), _play('movie1')], broken=['/catalog/series/show']))
        assert items == [('movie1', True)]
        assert not manager.is_ondeck_data_complete()


def _title(content_id, kind='movie', played=False):
    return {"content_id": content_id, "type": kind, "title": content_id, "user_state": {"played": played}}


class TestWatchlist:
    def _fetch(self, silo, episodes=3, **kwargs):
        manager = _manager(silo, **kwargs)
        return manager, [(os.path.basename(path)[:-4], user, kind)
                         for path, user, _, _, _, kind in manager.get_watchlist_media(episodes)]

    def test_unwatched_movies_and_next_episodes(self):
        silo = FakeSilo(lists={('roger', 'watchlist'): [_title('movie1'), _title('movie2', played=True),
                                                        _title('show', 'series')]})
        manager, items = self._fetch(silo)
        # Continues where the profile is (1x03), across the season break
        assert items == [('movie1', 'roger', 'movie'), ('show-1-3', 'roger', 'episode'),
                         ('show-2-1', 'roger', 'episode'), ('show-2-2', 'roger', 'episode')]
        assert manager.is_watchlist_data_complete()

    def test_favorites_only_when_enabled(self):
        silo = FakeSilo(lists={('kid', 'favorites'): [_title('movie1'), _title('show', 'series', played=True)]})
        assert self._fetch(silo)[1] == []
        assert self._fetch(silo, favorites=True)[1] == [('movie1', 'kid', 'movie')]

    def test_title_on_both_lists_counts_once(self):
        silo = FakeSilo(lists={('roger', 'watchlist'): [_title('movie1')], ('roger', 'favorites'): [_title('movie1')]})
        assert len(self._fetch(silo, favorites=True)[1]) == 1

    def test_everything_off_asks_nothing(self):
        silo = FakeSilo()
        assert self._fetch(silo, watchlist=False)[1] == []
        assert silo.calls == []

    def test_skipped_profile_and_disabled_account(self):
        silo = FakeSilo(lists={('roger', 'watchlist'): [_title('movie1')], ('kid', 'watchlist'): [_title('movie2')]})
        assert self._fetch(silo, skip_users=['kid'])[1] == [('movie1', 'roger', 'movie')]
        assert not any('/users/4' in path for path, _, _ in silo.calls)

    @pytest.mark.parametrize("broken, left", [
        ('/admin/users', 0), (CATALOG, 0), ('/admin/users/3/profiles/kid/catalog', 1),
        ('/admin/users/3/profiles/kid/catalog/items', 2)])
    def test_failures_mark_the_watchlist_incomplete(self, broken, left):
        silo = FakeSilo(lists={('roger', 'watchlist'): [_title('movie1')],
                               ('kid', 'watchlist'): [_title('show', 'series'), _title('movie2')]}, broken=[broken])
        manager, items = self._fetch(silo)
        assert len(items) == left
        assert not manager.is_watchlist_data_complete()
        assert manager.is_ondeck_data_complete()


class TestActiveSessions:
    def test_paths_and_count(self):
        silo = FakeSilo(sessions=[{"media_item_id": "movie1"}, {"media_item_id": "gone"}], missing=["gone"])
        assert _manager(silo).get_active_sessions() == ActiveSessions(2, ['/data/Movies/movie1.mkv'])

    def test_unmapped_session_still_counts(self):
        silo = FakeSilo(sessions=[{"media_item_id": "movie1"}])
        assert _manager(silo, path_mappings={}).get_active_sessions() == ActiveSessions(1, [])

    def test_failed_lookup_keeps_the_count(self):
        silo = FakeSilo(sessions=[{"media_item_id": "movie1"}], broken=[CATALOG])
        assert _manager(silo).get_active_sessions() == ActiveSessions(1, [])

    def test_server_down(self):
        assert _manager(FakeSilo(broken=['/admin/sessions'])).get_active_sessions() == ActiveSessions(0, [])


class TestAppIntegration:
    def _app(self, sessions, exit_if_active=False):
        app = PlexCacheApp.__new__(PlexCacheApp)
        app.config_manager = MagicMock(exit_if_active_session=exit_if_active)
        app.plex_manager = MagicMock()
        app.plex_manager.get_active_sessions.return_value = []
        app.jellyfin_manager = None
        app.silo_manager = MagicMock()
        app.silo_manager.get_active_sessions.return_value = sessions
        app.file_path_modifier = MagicMock()
        app.file_path_modifier.modify_file_paths.side_effect = lambda paths: [f"/real{p}" for p in paths]
        app.files_to_skip = []
        return app

    def test_playing_files_are_skipped(self):
        app = self._app(ActiveSessions(1, ['/data/a.mkv']))
        app._check_active_sessions()
        assert app.files_to_skip == ['/real/data/a.mkv']

    def test_exit_if_active_session(self):
        with pytest.raises(SystemExit, match="active session on Silo"):
            self._app(ActiveSessions(1, []), exit_if_active=True)._check_active_sessions()


class TestConfig:
    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch):
        for name in ('SILO_URL', 'SILO_API_KEY', 'SILO_PATH_MAPPINGS', 'SILO_SKIP_USERS',
                     'SILO_WATCHLIST_TOGGLE', 'SILO_FAVORITES_TOGGLE'):
            monkeypatch.delenv(name, raising=False)

    def _load(self, settings):
        config = ConfigManager("unused.json")
        config.settings_data = settings
        config._load_silo_config()
        return config.silo

    def test_off_by_default(self):
        assert not self._load({}).enabled

    def test_settings_file(self):
        silo = self._load({"silo_url": "http://silo", "silo_api_key": "k", "silo_path_mappings": MAPPINGS,
                           "silo_skip_users": "guest, kid"})
        assert silo.enabled
        assert (silo.path_mappings, silo.skip_users) == (MAPPINGS, ["guest", "kid"])

    def test_env_wins(self, monkeypatch):
        monkeypatch.setenv('SILO_URL', 'http://env')
        monkeypatch.setenv('SILO_API_KEY', 'env-key')
        monkeypatch.setenv('SILO_PATH_MAPPINGS', json.dumps(MAPPINGS))
        monkeypatch.setenv('SILO_SKIP_USERS', 'guest')
        silo = self._load({"silo_url": "http://file", "silo_path_mappings": {"/x": "/y"}, "silo_skip_users": ["kid"]})
        assert (silo.url, silo.api_key, silo.path_mappings, silo.skip_users) == (
            'http://env', 'env-key', MAPPINGS, ['guest'])

    def test_list_toggles(self, monkeypatch):
        silo = self._load({})
        assert (silo.watchlist_toggle, silo.favorites_toggle) == (True, False)
        monkeypatch.setenv('SILO_WATCHLIST_TOGGLE', 'false')
        silo = self._load({"silo_favorites_toggle": True})
        assert (silo.watchlist_toggle, silo.favorites_toggle) == (False, True)

    def test_invalid_env_mappings_keep_the_settings_file(self, monkeypatch):
        monkeypatch.setenv('SILO_PATH_MAPPINGS', '{nope')
        assert self._load({"silo_path_mappings": MAPPINGS}).path_mappings == MAPPINGS
