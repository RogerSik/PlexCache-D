"""Path translation shared by the optional media servers next to Plex (Jellyfin, Silo)."""

import logging
from typing import Dict, Iterable, List, Optional


def _normalize_prefix(prefix: str) -> str:
    """Drop trailing slashes so '/media/' and '/media' behave the same; '/' becomes ''."""
    return prefix.rstrip('/')


def _library_hint(path: str) -> str:
    """First two folders of a path (e.g. /media/TV/), enough to tell which mapping is missing."""
    parts = path.lstrip('/').split('/')[:-1][:2]
    return '/' + ''.join(f"{part}/" for part in parts)


class ServerPathMapper:
    """Translates one server's file paths into Plex paths, so the regular path_mappings apply."""

    def __init__(self, tag: str, setting: str, path_mappings: Optional[Dict[str, str]] = None):
        self.tag = tag
        self.setting = setting
        # Longest prefix first, so nested mappings win
        self.path_mappings = sorted(
            ((_normalize_prefix(s), _normalize_prefix(p)) for s, p in (path_mappings or {}).items()),
            key=lambda kv: len(kv[0]), reverse=True)
        self._reported_unmapped = set()

    def to_plex_path(self, path: str) -> Optional[str]:
        """Translate a server path into the Plex path space. None if no mapping matches."""
        for server_prefix, plex_prefix in self.path_mappings:
            # Match whole folders only, so /media does not also match /media2
            if path == server_prefix or path.startswith(server_prefix + '/'):
                return plex_prefix + path[len(server_prefix):]
        return None

    def to_plex_paths(self, paths: Iterable[str]) -> List[str]:
        """Plex-space paths without duplicates; unmapped ones are reported and left out."""
        result = []
        for path in dict.fromkeys(paths):
            plex_path = self.to_plex_path(path)
            if plex_path:
                result.append(plex_path)
            else:
                self._report_unmapped(path)
        return list(dict.fromkeys(result))

    def _report_unmapped(self, path: str) -> None:
        """Log an unmapped path at INFO once per library folder, so a wrong mapping is visible."""
        logging.debug(f"[{self.tag}] No {self.setting} entry for {path}, skipping")
        hint = _library_hint(path)
        if hint not in self._reported_unmapped:
            self._reported_unmapped.add(hint)
            logging.info(f"[{self.tag}] Skipping unmapped path {hint} - add it to {self.setting}")
