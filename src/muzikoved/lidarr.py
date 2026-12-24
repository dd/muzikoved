"""Связь с Lidarr через его API.

Как это работает и почему именно так — раздел «Связь с Lidarr» в README.
"""

from __future__ import annotations

import time
from pathlib import Path, PurePosixPath
from typing import Any

import requests

from muzikoved.config import Settings


class LidarrError(RuntimeError):
    """Lidarr недоступен или отказал. Запрос можно повторить."""


class LidarrClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.base = settings.lidarr.url.rstrip("/") + "/api/v1/"
        self.http = requests.Session()
        self.http.headers["X-Api-Key"] = settings.lidarr.api_key

    def _call(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        try:
            return self.http.request(method, self.base + path, timeout=60, **kwargs)
        except requests.RequestException as exc:
            raise LidarrError(f"Lidarr недоступен: {exc}") from exc

    def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self._call(method, path, **kwargs)
        if not response.ok:
            raise LidarrError(f"Lidarr ответил {response.status_code} на {path}")
        return response.json()

    # Пути: Lidarr может видеть те же папки по другим адресам.

    def to_local(self, path: str) -> Path:
        return _remap(path, self.settings.lidarr.downloads_path, self.settings.paths.downloads)

    def library_to_lidarr(self, path: Path) -> str:
        relative = path.relative_to(self.settings.paths.library)
        return str(PurePosixPath(self._library_root()) / relative)

    def _library_root(self) -> str:
        return self.settings.lidarr.library_path or str(self.settings.paths.library)

    def artist_dir(self, artist_path: str) -> str:
        """Папка исполнителя внутри библиотеки. Пусто, если она лежит не в ней."""
        try:
            relative = PurePosixPath(artist_path).relative_to(self._library_root())
        except ValueError:
            return ""
        return str(relative) if len(relative.parts) == 1 else ""

    # Загрузки

    def queue_ids(self) -> set[str]:
        ids: set[str] = set()
        page = 1
        while True:
            data = self._json(
                "GET",
                "queue",
                params={"page": page, "pageSize": 200, "includeUnknownArtistItems": "true"},
            )
            ids |= {r["downloadId"] for r in data["records"] if r.get("downloadId")}
            if page * 200 >= data["totalRecords"]:
                return ids
            page += 1

    def download_files(self, download_id: str) -> list[dict[str, Any]] | None:
        """Файлы готовой загрузки. ``None`` — у Lidarr нет её папки."""
        response = self._call(
            "GET",
            "manualimport",
            params={"downloadId": download_id, "filterExistingFiles": "false"},
        )
        if response.status_code == 500 and "Parameter 'path'" in _message(response):
            return None
        if not response.ok:
            raise LidarrError(f"Lidarr ответил {response.status_code} на manualimport")
        return response.json()

    def has_failed(self, download_id: str) -> bool:
        data = self._json("GET", "history", params={"downloadId": download_id, "pageSize": 100})
        return any(r["eventType"] == "downloadFailed" for r in data["records"])

    # Альбом

    def album(self, album_id: int) -> dict[str, Any]:
        return self._json("GET", f"album/{album_id}")

    def tracks(self, release_id: int) -> list[dict[str, Any]]:
        return self._json("GET", "track", params={"albumReleaseId": release_id})

    # Команды

    def command(self, name: str, wait: float = 300, **body: Any) -> None:
        """Выполнить команду и дождаться её конца."""
        command = self._json("POST", "command", json={"name": name, **body})
        deadline = time.monotonic() + wait
        while command["status"] not in ("completed", "failed", "aborted", "cancelled"):
            if time.monotonic() > deadline:
                raise LidarrError(f"Lidarr слишком долго выполняет {name}")
            time.sleep(1)
            command = self._json("GET", f"command/{command['id']}")
        if command["status"] != "completed":
            raise LidarrError(f"Lidarr не выполнил {name}: {command.get('message', '')}")

    def report_import(
        self, info: dict[str, Any], release_mbid: str, items: list[dict[str, Any]]
    ) -> bool:
        """Сказать Lidarr, какие файлы каким трекам соответствуют.

        ``items`` — словари с ``path``, ``track_mbid``, ``disc`` и ``track``.
        Возвращает ``False``, если в Lidarr нет этого издания.
        """
        album = self.album(info["album_id"])
        release = next(
            (r for r in album["releases"] if r["foreignReleaseId"] == release_mbid), None
        )
        if release is None:
            return False
        tracks = self.tracks(release["id"])
        by_mbid = {t["foreignTrackId"]: t["id"] for t in tracks}
        by_place = {(t["mediumNumber"], t["absoluteTrackNumber"]): t["id"] for t in tracks}
        files = []
        for item in items:
            track_id = by_mbid.get(item["track_mbid"]) or by_place.get(
                (item["disc"], item["track"])
            )
            if track_id is None:
                return False
            files.append(
                {
                    "path": self.library_to_lidarr(item["path"]),
                    "artistId": info["artist_id"],
                    "albumId": info["album_id"],
                    "albumReleaseId": release["id"],
                    "trackIds": [track_id],
                    "quality": info["quality"],
                    "downloadId": info["download_id"],
                    "disableReleaseSwitching": False,
                }
            )
        # replaceExistingFiles=False: иначе Lidarr сам удаляет старые файлы альбома.
        self.command("ManualImport", files=files, importMode="copy", replaceExistingFiles=False)
        after = self.tracks(release["id"])
        wanted = {f["trackIds"][0] for f in files}
        if not all(t["hasFile"] for t in after if t["id"] in wanted):
            raise LidarrError("Lidarr выполнил импорт, но не засчитал все треки")
        return True


def _message(response: requests.Response) -> str:
    try:
        return response.json().get("message", "")
    except ValueError:
        return ""


def _remap(path: str, theirs: str, ours: Path) -> Path:
    if not theirs:
        return Path(path)
    try:
        return ours / PurePosixPath(path).relative_to(theirs)
    except ValueError:
        return Path(path)
