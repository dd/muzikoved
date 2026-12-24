"""Обработка альбомов: от источника до библиотеки.

Источники: папка «Входящие», загрузки Lidarr и ручной запуск. Дальше все
альбомы проходят один и тот же путь. Состояние хранится в базе, поэтому после
перезапуска работа продолжается с того же места.
"""

from __future__ import annotations

import fcntl
import logging
import os
import shutil
import time
from pathlib import Path
from typing import Any

from muzikoved.config import Settings
from muzikoved.library import (
    ImportChoice,
    MetadataUnavailable,
    MusicLibrary,
    parse_release_id,
)
from muzikoved.lidarr import LidarrClient, LidarrError
from muzikoved.metadata import genre_key
from muzikoved.prepare.audio import AUDIO_EXTENSIONS
from muzikoved.prepare.pipeline import Status, prepare_album
from muzikoved.store import Store

log = logging.getLogger(__name__)

RETRY_DELAYS = (60, 300, 1800, 7200)
"""Паузы между повторами при временных сбоях, секунды."""
GONE_AFTER = 24 * 3600
"""Сколько секунд ждать пропавшую загрузку, прежде чем считать её отменённой.
Долго, потому что загрузки пропадают и тогда, когда Lidarr потерял связь с клиентом."""

# Статусы, при которых нужен человек.
ATTENTION = ("review", "quarantine", "failed")


class Service:
    def __init__(self, settings: Settings):
        self.settings = settings
        data = settings.paths.data
        data.mkdir(parents=True, exist_ok=True)
        if not os.access(data, os.W_OK):
            raise PermissionError(f"нет прав на запись в папку данных {data}")
        # Команда и сервис могут стартовать одновременно: базы создаёт кто-то один.
        with open(data / ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.store = Store(data / "muzikoved.db")
            self.library = MusicLibrary(settings, self.store)
        self.lidarr = LidarrClient(settings) if settings.lidarr.url else None
        self._inbox_seen: dict[str, str] = {}

    # Обработка

    def add(self, source: Path, signature: str = "", lidarr: dict | None = None) -> int:
        job_id = self.store.add_job(str(source), signature, lidarr)
        self.store.event("added", f"получен альбом «{source.name}»", job_id)
        return job_id

    def recover(self) -> None:
        """После перезапуска вернуть в очередь то, что не успели закончить."""
        for job in self.store.jobs("processing"):
            self.store.update_job(job["id"], status="queued")

    def run_queue(self) -> None:
        for job in self.store.jobs("queued"):
            if job["retry_at"] <= time.time():
                self.process(job["id"])

    def process(self, job_id: int) -> dict[str, Any]:
        """Провести альбом по всем шагам. Временные сбои повторяются позже."""
        if not self.store.claim_job(job_id):
            return self.store.job(job_id)
        try:
            self._process(job_id)
        except (MetadataUnavailable, LidarrError) as exc:
            self._retry(job_id, str(exc))
        except Exception as exc:
            log.exception("альбом %s", job_id)
            self._attention(job_id, "failed", "error", f"ошибка обработки: {exc}")
        return self.store.job(job_id)

    def _process(self, job_id: int) -> None:
        job = self.store.job(job_id)
        info = job["lidarr"]
        album_id = job["album_id"]
        if album_id is None:
            if not job["work"] or not Path(job["work"]).is_dir():
                if not self._prepare(job):
                    return
                job = self.store.job(job_id)
            album_id = self._import(job)
            if album_id is None:
                return
        if info and self.lidarr:
            self._report(job_id, info, album_id)
        if not self.settings.prepare.keep_work_dir:
            self._drop_work(job)
        album = self.library.album(album_id)
        self.store.update_job(job_id, status="imported", code="", reason="", work="")
        self.store.event("imported", f"в библиотеке: {album.albumartist} — {album.album}", job_id)

    def _prepare(self, job: dict[str, Any]) -> bool:
        result = prepare_album(Path(job["source"]), self.settings)
        for step in result.steps:
            self.store.event("prepare", step, job["id"])
        self.store.update_job(job["id"], work=str(result.path))
        if result.status is Status.READY:
            return True
        code = "prepare" if result.status is Status.REVIEW else "broken"
        self._attention(job["id"], result.status.value, code, result.reason)
        return False

    def _import(self, job: dict[str, Any]) -> int | None:
        info = job["lidarr"]
        choice = ImportChoice(**job["choice"])
        folder = Path(job["work"])
        options: dict[str, Any] = {}
        if info and self.lidarr:
            options["artist_dir"] = self.lidarr.artist_dir(info["artist_path"])
            if not options["artist_dir"]:
                self._attention(
                    job["id"],
                    "review",
                    "lidarr_path",
                    f"папка исполнителя в Lidarr ({info['artist_path']}) должна лежать"
                    " прямо в библиотеке",
                )
                return None
            if not self.library.is_valid_folder(options["artist_dir"]):
                self._attention(
                    job["id"],
                    "review",
                    "lidarr_path",
                    f"beets не может создать папку «{options['artist_dir']}»: переименуйте"
                    " папку исполнителя в Lidarr (без точки в конце и особых знаков)",
                )
                return None
            options["release_group"] = info["release_group"]
            if not choice.release_id:
                options["release_ids"] = self._ordered_releases(info["album_id"], folder)
        outcome = self.library.import_folder(folder, choice, **options)
        self.store.update_job(job["id"], candidates=outcome.candidates)
        if not outcome.imported:
            self._attention(job["id"], "review", outcome.code, outcome.reason)
            return None
        # Запоминаем сразу: если дальше сбой, повтор не импортирует альбом ещё раз.
        self.store.update_job(job["id"], album_id=outcome.album_id)
        return outcome.album_id

    def _ordered_releases(self, album_id: int, folder: Path) -> list[str]:
        """Издания заказанного альбома, у которых столько же треков, сколько файлов."""
        count = sum(1 for p in folder.rglob("*") if p.suffix.lower() in AUDIO_EXTENSIONS)
        releases = self.lidarr.album(album_id)["releases"]
        same = [r["foreignReleaseId"] for r in releases if r["trackCount"] == count]
        return same or [r["foreignReleaseId"] for r in releases]

    def _report(self, job_id: int, info: dict[str, Any], album_id: int) -> None:
        album = self.library.album(album_id)
        items = [
            {
                "path": i.filepath,
                "track_mbid": i.mb_releasetrackid,
                "disc": i.disc,
                "track": i.track,
            }
            for i in album.items()
        ]
        if self.lidarr.report_import(info, album.mb_albumid, items):
            self.store.event("lidarr", "Lidarr отметил альбом импортированным", job_id)
        else:
            self.store.event(
                "lidarr", "не связан с Lidarr: там нет этого издания или трека", job_id
            )

    def _attention(self, job_id: int, status: str, code: str, reason: str) -> None:
        self.store.update_job(job_id, status=status, code=code, reason=reason)
        self.store.event(status, reason, job_id)

    def _retry(self, job_id: int, reason: str) -> None:
        attempts = self.store.job(job_id)["attempts"]
        if attempts >= len(RETRY_DELAYS):
            self._attention(job_id, "failed", "unavailable", reason)
            return
        delay = RETRY_DELAYS[attempts]
        self.store.update_job(
            job_id,
            status="queued",
            code="retry",
            reason=reason,
            attempts=attempts + 1,
            retry_at=time.time() + delay,
        )
        self.store.event("retry", f"{reason}; повтор через {delay // 60} мин", job_id)

    # Решения человека

    def resolve(
        self, job_id: int, release: str = "", as_is: bool = False, duplicate: str = ""
    ) -> dict[str, Any]:
        """Продолжить альбом с выбранным релизом, как есть или с решением о дубле."""
        job = self.store.job(job_id)
        if job is None:
            raise LookupError(f"нет альбома {job_id}")
        if job["status"] not in ATTENTION:
            raise ValueError("этот альбом не ждёт решения")
        if job["code"] == "source":
            raise ValueError("не ясно, где альбом: добавьте его папку командой import")
        if job["code"] in ("prepare", "broken"):
            # Файлы могли исправить, поэтому начинаем с источника.
            self._drop_work(job)
        choice = dict(job["choice"])
        if release:
            choice |= {"release_id": parse_release_id(release), "as_is": False}
        if as_is:
            choice |= {"release_id": "", "as_is": True}
        if duplicate:
            choice["duplicate"] = duplicate
        self.store.update_job(job_id, choice=choice, status="queued", attempts=0, retry_at=0)
        self.store.event("resolved", "решение принято, продолжаю", job_id)
        return self.process(job_id)

    def dismiss(self, job_id: int) -> None:
        """Закрыть задачу без импорта. Исходные файлы остаются на месте."""
        job = self.store.job(job_id)
        if job is None:
            raise LookupError(f"нет альбома {job_id}")
        if job["status"] not in ATTENTION:
            raise ValueError("этот альбом не ждёт решения")
        self._drop_work(job)
        self.store.update_job(job_id, status="dismissed")
        self.store.event("dismissed", "задача закрыта без импорта", job_id)

    def _drop_work(self, job: dict[str, Any]) -> None:
        """Удалить временную копию альбома. Карантин и источник не трогаем."""
        work = Path(job["work"]) if job["work"] else None
        if work and work.parent == self.settings.paths.work:
            shutil.rmtree(work, ignore_errors=True)
        self.store.update_job(job["id"], work="")

    def add_genre_rule(self, source: str, target: str) -> int:
        """Слить жанр с другим и применить это ко всей библиотеке."""
        if not genre_key(source):
            raise ValueError("пустой жанр")
        self.store.set_genre_rule(genre_key(source), target)
        changed = self.library.apply_all()
        self.store.event("genres", f"«{source}» → «{target or 'удалить'}», файлов: {changed}")
        return changed

    # Папка «Входящие»

    def scan_inbox(self) -> None:
        """Найти новые альбомы. Берём папку, только когда она перестала меняться."""
        inbox = self.settings.paths.inbox
        if not inbox.is_dir():
            return
        current: dict[str, str] = {}
        for entry in sorted(inbox.iterdir()):
            if entry.name.startswith("."):
                continue
            signature, has_audio = _signature(entry)
            if not has_audio or self.store.known_source(str(entry), signature):
                continue
            current[str(entry)] = signature
            if self._inbox_seen.get(str(entry)) == signature:
                self.add(entry, signature)
        self._inbox_seen = current

    # Загрузки Lidarr

    def on_webhook(self, payload: dict[str, Any]) -> bool:
        """Запомнить начатую загрузку. Возвращает ``True``, если событие нам нужно."""
        download_id = payload.get("downloadId")
        if payload.get("eventType") != "Grab" or not download_id:
            return False
        title = (payload.get("release") or {}).get("releaseTitle") or download_id
        self.store.add_download(download_id, title, payload)
        self.store.event("grab", f"Lidarr начал скачивать «{title}»")
        return True

    def check_downloads(self) -> None:
        """Забрать готовые загрузки: они пропадают из очереди Lidarr, но их файлы доступны."""
        waiting = self.store.waiting_downloads()
        if not waiting or not self.lidarr:
            return
        active = self.lidarr.queue_ids()
        for download in waiting:
            if download["download_id"] in active:
                self.store.update_download(download["download_id"], missing_since=0, signature="")
            else:
                self._check_finished(download)

    def _check_finished(self, download: dict[str, Any]) -> None:
        download_id = download["download_id"]
        if self.lidarr.has_failed(download_id):
            self.store.update_download(download_id, status="failed")
            self.store.event("failed", f"Lidarr: загрузка не удалась «{download['title']}»")
            return
        files = self.lidarr.download_files(download_id)
        if not files:
            self._miss(download)
            return
        # Берём, только если файлы не изменились с прошлой проверки: очередь
        # пустеет и тогда, когда Lidarr на время потерял клиент загрузок.
        signature = str(sorted((f["path"], f["size"]) for f in files))
        if signature != download["signature"]:
            self.store.update_download(download_id, signature=signature)
            return
        self._take(download, files)

    def _miss(self, download: dict[str, Any]) -> None:
        since = download["missing_since"]
        if not since:
            self.store.update_download(download["download_id"], missing_since=time.time())
        elif time.time() - since > GONE_AFTER:
            self.store.update_download(download["download_id"], status="cancelled")
            self.store.event("cancelled", f"загрузка отменена «{download['title']}»")

    def _take(self, download: dict[str, Any], files: list[dict[str, Any]]) -> None:
        payload = download["data"]
        artist, albums = payload["artist"], payload["albums"]
        source = _download_root(
            [self.lidarr.to_local(f["path"]) for f in files], self.settings.paths.downloads
        )
        info = {
            "download_id": download["download_id"],
            "artist_id": artist["id"],
            "artist_path": artist["path"],
            "album_id": albums[0]["id"],
            "release_group": albums[0]["mbId"],
            "quality": files[0]["quality"],
        }
        job_id = self.add(source or self.settings.paths.downloads, lidarr=info)
        self.store.update_download(download["download_id"], status="taken")
        if len(albums) > 1 or source is None:
            reason = (
                f"в одной загрузке несколько альбомов: {len(albums)}"
                if len(albums) > 1
                else "файлы загрузки лежат не в отдельной папке"
            )
            self._attention(job_id, "review", "source", reason)


def _signature(path: Path) -> tuple[str, bool]:
    """Отпечаток содержимого (число файлов, размер, время) и есть ли там звук."""
    files = [path] if path.is_file() else [p for p in path.rglob("*") if p.is_file()]
    stats = [p.stat() for p in files]
    latest = max((s.st_mtime_ns for s in stats), default=0)
    signature = f"{len(files)}:{sum(s.st_size for s in stats)}:{latest}"
    return signature, any(p.suffix.lower() in AUDIO_EXTENSIONS for p in files)


def _download_root(files: list[Path], downloads: Path) -> Path | None:
    """Папка альбома по списку его файлов. ``None``, если отдельной папки нет."""
    root = Path(os.path.commonpath([f.parent for f in files]))
    if root != downloads and root not in downloads.parents:
        audio = {p for p in root.rglob("*") if p.suffix.lower() in AUDIO_EXTENSIONS}
        if audio <= set(files):
            return root
    # Рядом лежит чужая музыка: это общая папка загрузок, целиком её брать нельзя.
    return files[0] if len(files) == 1 else None
