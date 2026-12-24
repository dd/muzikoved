"""Подготовка альбома: от скачанной папки до набора треков, готовых для beets.

Исходная папка не меняется. Вся работа идёт с копией во временной папке.
Схема шагов — раздел «Подготовка файлов» в README.
"""

from __future__ import annotations

import logging
import re
import shlex
import shutil
import subprocess
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from muzikoved.config import Settings
from muzikoved.prepare import audio, cue, tags
from muzikoved.prepare.audio import AudioError, AudioInfo
from muzikoved.prepare.cue import CueError, CueSheet

log = logging.getLogger(__name__)

QUARANTINE_NOTE = "muzikoved-quarantine.txt"


class Status(str, Enum):
    READY = "ready"
    """Треки готовы, можно передавать в beets."""
    REVIEW = "review"
    """Нужна ручная проверка."""
    QUARANTINE = "quarantine"
    """Битые файлы или поддельный FLAC."""


@dataclass
class PrepareResult:
    source: Path
    status: Status
    path: Path
    """Папка с результатом: временная (ready, review) или в карантине."""
    reason: str = ""
    tracks: list[Path] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)
    """Что было сделано, по-человечески."""

    def to_dict(self) -> dict:
        return {
            "source": str(self.source),
            "status": self.status.value,
            "path": str(self.path),
            "reason": self.reason,
            "tracks": [str(t) for t in self.tracks],
            "steps": self.steps,
        }


class _Stop(Exception):
    def __init__(self, status: Status, reason: str):
        super().__init__(reason)
        self.status = status
        self.reason = reason


@dataclass
class _Image:
    """Альбом одним файлом плюс CUE."""

    audio: AudioInfo
    cue_path: Path
    sheet: CueSheet
    cue_file: cue.CueFile


def prepare_album(source: Path, settings: Settings) -> PrepareResult:
    """Подготовить альбом из папки (или одного файла) ``source``."""
    source = source.resolve()
    if not source.exists():
        raise FileNotFoundError(source)

    work = _copy_to_work(source, settings.paths.work)
    result = PrepareResult(source=source, status=Status.READY, path=work)
    result.steps.append(f"скопировано во временную папку {work}")
    try:
        _run_steps(work, settings, result)
    except _Stop as stop:
        result.status, result.reason = stop.status, stop.reason
        if stop.status is Status.QUARANTINE:
            result.path = _move_to_quarantine(work, settings.paths.quarantine, stop.reason)
            result.tracks = []
        log.info("%s: %s — %s", source.name, stop.status.value, stop.reason)
    return result


def _run_steps(work: Path, settings: Settings, result: PrepareResult) -> None:
    opts = settings.prepare
    cue_paths = sorted(p for p in work.rglob("*") if p.is_file() and p.suffix.lower() == ".cue")
    audio_paths = sorted(p for p in work.rglob("*") if audio.is_audio_file(p))
    if not audio_paths:
        raise _Stop(Status.REVIEW, "в папке нет аудиофайлов")

    infos = {p: _probe_or_quarantine(p) for p in audio_paths}

    # 1. Что в папке: образы с CUE или отдельные треки.
    images = _find_images(cue_paths, infos, result)
    image_files = {img.audio.path for img in images}
    loose = [p for p in audio_paths if p not in image_files]

    if images and loose:
        raise _Stop(
            Status.REVIEW,
            "в папке и альбом одним файлом с CUE, и отдельные треки: непонятно, что брать",
        )
    if not images:
        limit = opts.single_file_review_minutes * 60
        if all(infos[p].duration > limit for p in loose):
            raise _Stop(
                Status.REVIEW,
                "альбом одним файлом без CUE: точки разреза нужно задать вручную",
            )

    # 2. Разрезка по CUE.
    tracks: list[Path] = list(loose)
    for disc, image in enumerate(images, 1):
        try:
            cue.check_against_duration(
                image.cue_file, image.audio.duration, opts.cue_length_tolerance
            )
        except CueError as exc:
            raise _Stop(Status.REVIEW, f"{image.cue_path.name}: {exc}") from None
        disc_info = (disc, len(images)) if len(images) > 1 else None
        tracks += _split_image(image, disc_info, opts.flac_compression, result)

    # 3. Кодировка тегов.
    fixed = 0
    for path in tracks:
        try:
            if tags.fix_tags_encoding(path):
                fixed += 1
        except tags.TagError as exc:
            log.warning("%s", exc)
    if fixed:
        result.steps.append(f"исправлены кракозябры в тегах: {fixed} файлов")

    # 4. Целостность и поддельный FLAC.
    for path in tracks:
        info = audio.probe(path) if path not in infos else infos[path]
        error = audio.check_integrity(path, info)
        if error:
            raise _Stop(Status.QUARANTINE, f"{path.name}: файл повреждён: {error}")
        if info.is_flac and opts.fake_flac_command:
            verdict = _fake_flac_check(path, opts.fake_flac_command)
            if verdict:
                raise _Stop(Status.QUARANTINE, f"{path.name}: похоже на поддельный FLAC: {verdict}")
    result.steps.append("файлы целы")

    # 5. Lossless, но не FLAC → FLAC.
    if opts.convert_to_flac:
        converted = []
        for i, path in enumerate(tracks):
            info = infos.get(path) or audio.probe(path)
            if info.lossless and not info.is_flac:
                tracks[i] = _convert(info, opts.flac_compression)
                converted.append(path.name)
        if converted:
            result.steps.append(f"переведено в FLAC: {len(converted)} файлов")

    result.tracks = sorted(tracks)


def _probe_or_quarantine(path: Path) -> AudioInfo:
    try:
        return audio.probe(path)
    except AudioError as exc:
        raise _Stop(Status.QUARANTINE, str(exc)) from None


def _find_images(
    cue_paths: list[Path], infos: dict[Path, AudioInfo], result: PrepareResult
) -> list[_Image]:
    """Найти пары «один большой файл + CUE»."""
    images: list[_Image] = []
    for cue_path in cue_paths:
        try:
            sheet = cue.read_cue(cue_path)
        except CueError as exc:
            raise _Stop(Status.REVIEW, f"{cue_path.name}: {exc}") from None

        # Сохраняем CUE в UTF-8, чтобы в ручной проверке он читался нормально.
        if sheet.encoding not in ("utf-8", "utf-8-sig"):
            cue.write_cue(sheet, cue_path)
            result.steps.append(f"{cue_path.name}: переведён из {sheet.encoding} в UTF-8")

        # CUE с несколькими FILE описывает уже разрезанные треки.
        if len(sheet.files) != 1:
            continue
        target = _resolve_cue_target(cue_path, sheet.files[0].name, infos)
        if target is None:
            raise _Stop(Status.REVIEW, f"{cue_path.name}: не найден файл «{sheet.files[0].name}»")
        if len(sheet.files[0].tracks) < 2:
            continue
        images.append(_Image(infos[target], cue_path, sheet, sheet.files[0]))
    return images


def _resolve_cue_target(cue_path: Path, name: str, infos: dict[Path, AudioInfo]) -> Path | None:
    """Найти файл, на который ссылается CUE.

    Часто имя в CUE не совпадает с реальным: «CD.wav» вместо «CD.flac»
    или имя в другой кодировке. Тогда ищем по имени без расширения, а затем
    берём единственный аудиофайл рядом с CUE.
    """
    folder = cue_path.parent
    name = Path(name.replace("\\", "/")).name
    nearby = [p for p in infos if p.parent == folder]
    for p in nearby:
        if p.name.lower() == name.lower():
            return p
    for stem in (Path(name).stem, cue_path.stem):
        matches = [p for p in nearby if p.stem.lower() == stem.lower()]
        if len(matches) == 1:
            return matches[0]
    if len(nearby) == 1:
        return nearby[0]
    return None


def _split_image(
    image: _Image, disc: tuple[int, int] | None, compression: int, result: PrepareResult
) -> list[Path]:
    info, sheet = image.audio, image.sheet
    ext = ".flac" if info.lossless else info.path.suffix.lower()
    base_tags = _image_tags(info.path)
    cue_tracks = image.cue_file.tracks
    total = len(cue_tracks)

    out_paths: list[Path] = []
    for i, track in enumerate(cue_tracks):
        end = cue_tracks[i + 1].start if i + 1 < total else None
        title = track.title or f"Track {track.number:02d}"
        out = info.path.parent / f"{track.number:02d} - {safe_name(title)}{ext}"
        try:
            audio.cut(info, track.start, end, out, compression)
        except AudioError as exc:
            raise _Stop(Status.REVIEW, str(exc)) from None

        track_tags: tags.Tags = {
            "album": [sheet.title] if sheet.title else base_tags.get("album", []),
            "albumartist": [sheet.performer]
            if sheet.performer
            else base_tags.get("albumartist", []),
            "artist": [track.performer or sheet.performer]
            if (track.performer or sheet.performer)
            else base_tags.get("artist", []),
            "title": [title],
            "tracknumber": [str(track.number)],
            "tracktotal": [str(total)],
            "date": [sheet.date] if sheet.date else base_tags.get("date", []),
            "genre": [sheet.genre] if sheet.genre else base_tags.get("genre", []),
            "isrc": [track.isrc] if track.isrc else [],
            "composer": [track.songwriter] if track.songwriter else [],
        }
        if disc:
            track_tags["discnumber"] = [str(disc[0])]
            track_tags["disctotal"] = [str(disc[1])]
        try:
            tags.write_tags(out, track_tags, replace=True)
        except tags.TagError as exc:
            log.warning("%s", exc)
        out_paths.append(out)

    info.path.unlink()
    image.cue_path.unlink()
    result.steps.append(f"{info.path.name}: разрезан по CUE, треков: {total}")
    return out_paths


def _image_tags(path: Path) -> tags.Tags:
    try:
        return tags.read_tags(path)
    except tags.TagError:
        return {}


def _convert(info: AudioInfo, compression: int) -> Path:
    out = info.path.with_suffix(".flac")
    if out.exists():
        out = info.path.with_name(info.path.stem + ".converted.flac")
    try:
        old_tags = tags.read_tags(info.path)
    except tags.TagError:
        old_tags = {}
    audio.to_flac(info, out, compression)
    if old_tags:
        tags.write_tags(out, {k: v for k, v in old_tags.items() if k in tags.TEXT_FIELDS})
    info.path.unlink()
    return out


def _fake_flac_check(path: Path, command: str) -> str | None:
    """Запустить внешний детектор. Возвращает причину, если FLAC поддельный."""
    cmd = [part.replace("{file}", str(path)) for part in shlex.split(command)]
    if not any("{file}" in part for part in shlex.split(command)):
        cmd.append(str(path))
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=600)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("проверка на поддельный FLAC не удалась: %s", exc)
        return None
    if proc.returncode == 1:
        return (proc.stdout.strip() or proc.stderr.strip() or "детектор сообщил о подделке")[:500]
    if proc.returncode != 0:
        log.warning(
            "детектор поддельного FLAC завершился с кодом %s: %s",
            proc.returncode,
            proc.stderr.strip(),
        )
    return None


def _copy_to_work(source: Path, work_root: Path) -> Path:
    work_root.mkdir(parents=True, exist_ok=True)
    work = (
        work_root
        / f"{safe_name(source.stem if source.is_file() else source.name)}-{uuid.uuid4().hex[:8]}"
    )
    if source.is_dir():
        shutil.copytree(source, work, symlinks=False)
    else:
        work.mkdir()
        shutil.copy2(source, work / source.name)
    # Копия должна быть доступна для записи, даже если исходник только для чтения.
    for p in [work, *work.rglob("*")]:
        p.chmod(p.stat().st_mode | 0o200)
    return work


def _move_to_quarantine(work: Path, quarantine_root: Path, reason: str) -> Path:
    quarantine_root.mkdir(parents=True, exist_ok=True)
    target = quarantine_root / work.name
    shutil.move(str(work), target)
    (target / QUARANTINE_NOTE).write_text(reason + "\n", encoding="utf-8")
    return target


_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def safe_name(name: str, limit: int = 120) -> str:
    """Имя файла без символов, запрещённых в Windows, macOS и Linux."""
    cleaned = _UNSAFE.sub("_", name).strip().rstrip(".")
    return cleaned[:limit] or "untitled"
