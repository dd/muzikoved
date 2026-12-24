"""Библиотека: единственное место, где сервис обращается к beets."""

from __future__ import annotations

import logging
import os
import re
import shutil
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import beets
import requests
from beets import plugins
from beets.autotag import AlbumMatch, Recommendation
from beets.importer import Action, DuplicateAction, ImportSession, ImportTask
from beets.library import Album
from beets.library import Library as BeetsLibrary
from beets.util import sanitize_path

from muzikoved.config import Settings
from muzikoved.metadata import ALBUM_KEY, Layers
from muzikoved.store import Store

log = logging.getLogger(__name__)

# Папка исполнителя, заданная Lidarr. Без неё берётся имя исполнителя.
ARTIST_DIR = "mzk_artist_dir"
_ARTIST = f"%ifdef{{{ARTIST_DIR},${ARTIST_DIR},$albumartist}}"
_ALBUM = "%if{$mzk_year,$mzk_year - }$album%aunique{}"
_TRACK = "%if{$mzk_multidisc,$disc-}$track - $title"


class MetadataUnavailable(RuntimeError):
    """MusicBrainz не ответил. Это не значит, что релиза нет: нужно повторить."""


@dataclass
class ImportChoice:
    """Что решил человек. По умолчанию решение принимается автоматически."""

    release_id: str = ""
    as_is: bool = False
    duplicate: str = ""
    """Если альбом уже есть: ``replace`` — заменить, ``keep`` — оставить оба."""


@dataclass
class ImportOutcome:
    imported: bool
    code: str = ""
    reason: str = ""
    album_id: int | None = None
    candidates: list[dict[str, Any]] = field(default_factory=list)


class _Session(ImportSession):
    """Импорт одного альбома без вопросов: сомнения становятся задачей для человека."""

    def __init__(
        self,
        lib: BeetsLibrary,
        folder: Path,
        settings: Settings,
        choice: ImportChoice,
        release_group: str,
        artist_dir: str,
    ):
        super().__init__(lib, None, [os.fsencode(folder)])
        self.settings = settings
        self.choice = choice
        self.release_group = release_group
        self.artist_dir = artist_dir
        self.outcome = ImportOutcome(False, "no_files", "beets не нашёл в папке треков")
        self.replaced: Album | None = None
        self.replaced_keys: dict[str, Any] = {}
        self.task: ImportTask | None = None

    def should_resume(self, path: bytes) -> bool:
        return False

    def choose_match(self, task: ImportTask) -> AlbumMatch | Action:
        candidates = list(task.candidates or [])
        self.outcome = ImportOutcome(False, candidates=[describe(c) for c in candidates[:10]])
        if self.choice.as_is:
            decision: AlbumMatch | Action = Action.ASIS
        else:
            problem = self._problem(candidates, task.rec)
            if problem:
                self.outcome.code, self.outcome.reason = problem
                return Action.SKIP
            decision = candidates[0]
        self.outcome.imported = True
        self.task = task
        if self.artist_dir:
            for item in task.items:
                item[ARTIST_DIR] = self.artist_dir
        return decision

    def _problem(
        self, candidates: list[AlbumMatch], rec: Recommendation | None
    ) -> tuple[str, str] | None:
        if not candidates:
            return "no_match", "релиз не найден в MusicBrainz"
        best = candidates[0]
        if best.extra_items:
            names = ", ".join(i.title or i.filepath.name for i in best.extra_items[:3])
            return "track_count", f"в папке есть треки, которых нет в релизе: {names}"
        if self.choice.release_id:
            return None  # человек уже выбрал релиз
        if best.extra_tracks:
            return "track_count", f"не хватает треков: {len(best.extra_tracks)}"
        if self.release_group and best.info.releasegroup_id != self.release_group:
            return "wrong_album", "найден другой альбом, не тот, что заказан в Lidarr"
        limit = self.settings.match.max_length_diff
        for item, track in best.item_info_pairs:
            if track.length and abs(item.length - track.length) > limit:
                diff = abs(item.length - track.length)
                return "length", f"«{track.title}» отличается по длительности на {diff:.0f} с"
        if rec != Recommendation.strong:
            return "weak_match", "нет уверенного совпадения, выберите релиз"
        # Издания одного альбома похожи между собой, а вот два разных альбома
        # с почти одинаковой оценкой должен различить человек.
        gap = float(beets.config["match"]["strong_rec_thresh"].as_number())
        for other in candidates[1:]:
            if (
                other.info.releasegroup_id != best.info.releasegroup_id
                and float(other.distance) - float(best.distance) < gap
            ):
                return "ambiguous", "подходят несколько разных альбомов"
        return None

    def get_duplicate_action(self, task: ImportTask, found_duplicates: list) -> DuplicateAction:
        if self.choice.duplicate == "keep":
            return DuplicateAction.KEEP
        if self.choice.duplicate == "replace":
            self.replaced = found_duplicates[0]
            self.replaced_keys = Layers.keys(self.replaced)
            _keep_copy(self.replaced, self.settings.paths.quarantine / "replaced")
            return DuplicateAction.REMOVE
        self.outcome.imported = False
        self.outcome.code = "duplicate"
        self.outcome.reason = "такой альбом уже есть в библиотеке"
        return DuplicateAction.SKIP

    def choose_item(self, task: ImportTask) -> Action:
        return Action.SKIP


def _keep_copy(album: Album, root: Path) -> None:
    """Сохранить файлы заменяемого альбома: beets удалит их из библиотеки."""
    target = root / f"{album.id}-{datetime.now():%Y%m%d-%H%M%S}"
    target.mkdir(parents=True)
    for item in album.items():
        copy = target / f"{item.disc or 1}-{item.filepath.name}"
        try:
            os.link(item.filepath, copy)
        except OSError:
            shutil.copy2(item.filepath, copy)


def describe(match: AlbumMatch) -> dict[str, Any]:
    info = match.info
    return {
        "release_id": info.album_id,
        "release_group_id": info.releasegroup_id,
        "artist": info.artist,
        "album": info.album,
        "year": info.year,
        "country": info.country,
        "media": info.media,
        "label": info.label,
        "tracks": len(info.tracks),
        "missing": len(match.extra_tracks),
        "extra": len(match.extra_items),
        "similarity": round((1 - float(match.distance)) * 100),
        "url": f"https://musicbrainz.org/release/{info.album_id}",
    }


def parse_release_id(text: str) -> str:
    """Достать MBID релиза из ссылки или самого MBID."""
    text = text.strip()
    if "musicbrainz.org" in text and "/release/" not in text:
        raise ValueError("нужна ссылка на релиз, вида https://musicbrainz.org/release/…")
    match = re.search(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", text.lower())
    if not match:
        raise ValueError("не похоже на ссылку или MBID релиза")
    return match.group(0)


class MusicLibrary:
    def __init__(self, settings: Settings, store: Store):
        self.settings = settings
        self.layers = Layers(store)
        self.lock = threading.RLock()
        self._configure()
        self.lib = BeetsLibrary(
            os.fspath(settings.paths.data / "beets" / "library.db"),
            os.fspath(settings.paths.library),
        )

    def _configure(self) -> None:
        home = self.settings.paths.data / "beets"
        home.mkdir(parents=True, exist_ok=True)
        os.environ["BEETSDIR"] = str(home)
        config = beets.config
        config.clear()
        config.read()  # необязательный config.yaml в папке beets дополняет настройки
        config.set(
            {
                "library": str(home / "library.db"),
                "directory": str(self.settings.paths.library),
                "statefile": str(home / "state.pickle"),
                "threaded": False,
                "raise_on_error": True,
                "timeout": 30,
                "import": {
                    "copy": True,
                    "move": False,
                    "write": True,
                    "resume": False,
                    "incremental": False,
                    "autotag": True,
                    "flat": True,  # вся папка — один альбом, даже если в ней CD1 и CD2
                },
                "paths": {
                    "default": f"{_ARTIST}/{_ALBUM}/{_TRACK}",
                    "comp": f"{_ARTIST}/{_ALBUM}/{_TRACK}",
                },
                "musicbrainz": {"genres": True},
                "plugins": ["musicbrainz", "inline"],
                "item_fields": {
                    # Год первого выхода альбома, а не переиздания.
                    "mzk_year": "original_year or year or 0",
                    "mzk_multidisc": "1 if disctotal and disctotal > 1 else 0",
                },
            }
        )
        plugins.load_plugins()

    def is_valid_folder(self, name: str) -> bool:
        """Сохранит ли beets такое имя папки без изменений."""
        return sanitize_path(name, self.lib.replacements) == name

    def import_folder(
        self,
        folder: Path,
        choice: ImportChoice | None = None,
        release_ids: list[str] | None = None,
        release_group: str = "",
        artist_dir: str = "",
    ) -> ImportOutcome:
        """Найти релиз и скопировать альбом в библиотеку."""
        choice = choice or ImportChoice()
        ids = [choice.release_id] if choice.release_id else (release_ids or [])
        with self.lock, _network_errors():
            beets.config["import"]["search_ids"].set(ids)
            session = _Session(self.lib, folder, self.settings, choice, release_group, artist_dir)
            session.run()
            outcome = session.outcome
            if not outcome.imported or session.task is None:
                return outcome
            album = self.lib.get_album(session.task.album.id)
            self.layers.adopt(album, session.replaced_keys)
            self.layers.snapshot(album)
            self.layers.apply(album)
            outcome.album_id = album.id
            return outcome

    def album(self, album_id: int) -> Album:
        album = self.lib.get_album(album_id)
        if album is None:
            raise LookupError(f"в библиотеке нет альбома {album_id}")
        return album

    def refresh(self, album_id: int) -> int:
        """Обновить альбом из MusicBrainz, сохранив правила и ручные правки."""
        from beetsplug.mbsync import MBSyncPlugin

        with self.lock, _network_errors():
            album = self.album(album_id)
            if not album.mb_albumid:
                raise LookupError("альбом импортирован без релиза, обновлять неоткуда")
            self.layers.restore_base(album)
            try:
                MBSyncPlugin().albums(
                    self.lib, [f"id:{album_id}"], move=False, pretend=False, write=False, limit=None
                )
                self.layers.snapshot(self.album(album_id))
            finally:
                # Даже если MusicBrainz не ответил, правки должны вернуться на место.
                changed = self.layers.apply(self.album(album_id))
            return changed

    def apply_all(self) -> int:
        """Заново собрать метаданные всей библиотеки, например после нового правила."""
        with self.lock:
            return sum(self.layers.apply(a) for a in self.managed_albums())

    def plan_all(self) -> list[dict[str, Any]]:
        with self.lock:
            return [c for a in self.managed_albums() for c in self.layers.plan(a)]

    def managed_albums(self) -> list[Album]:
        return [a for a in self.lib.albums() if a.get(ALBUM_KEY)]


@contextmanager
def _network_errors() -> Iterator[None]:
    try:
        yield
    except requests.exceptions.RequestException as exc:
        raise MetadataUnavailable(f"MusicBrainz недоступен: {exc}") from exc
