"""Чтение и запись тегов через mutagen в едином виде для всех форматов.

Теги представлены словарём ``{"artist": ["Кино"], "title": [...], ...}``
с именами в стиле Vorbis comments (как в FLAC). Для MP3 и M4A mutagen
сам переводит их в нужные поля.
"""

from __future__ import annotations

from pathlib import Path

import mutagen
from mutagen.easyid3 import EasyID3
from mutagen.easymp4 import EasyMP4Tags
from mutagen.id3 import ID3

from muzikoved.prepare.encoding import fix_mojibake

Tags = dict[str, list[str]]

# Поля, которые переносим при конвертации и разрезке.
TEXT_FIELDS = (
    "title",
    "artist",
    "album",
    "albumartist",
    "date",
    "genre",
    "tracknumber",
    "tracktotal",
    "discnumber",
    "disctotal",
    "composer",
    "isrc",
    "comment",
)


class TagError(RuntimeError):
    pass


def _open(path: Path) -> mutagen.FileType:
    try:
        audio = mutagen.File(path, easy=True)
    except mutagen.MutagenError as exc:
        raise TagError(f"{path.name}: не удалось прочитать теги: {exc}") from None
    if audio is None:
        raise TagError(f"{path.name}: формат тегов не поддерживается")
    return audio


def _view(audio: mutagen.FileType):
    """Теги файла в «простом» виде.

    Для WAV и AIFF mutagen не даёт простого интерфейса к ID3, поэтому
    оборачиваем их ID3 в EasyID3 сами.
    """
    if isinstance(audio.tags, ID3):
        easy = EasyID3()
        easy._EasyID3__id3 = audio.tags  # noqa: SLF001 — у EasyID3 нет публичного способа
        return easy
    return audio.tags


def _uses_slash_numbers(view) -> bool:
    """MP3, WAV и M4A хранят номер трека как «3/12», а не отдельным полем."""
    return isinstance(view, (EasyID3, EasyMP4Tags))


def read_tags(path: Path) -> Tags:
    audio = _open(path)
    tags: Tags = {}
    if audio.tags is None:
        return tags
    view = _view(audio)
    for key in view.keys():
        try:
            values = [str(v) for v in view[key]]
        except (KeyError, ValueError):
            continue
        if values:
            tags[key.lower()] = values
    if _uses_slash_numbers(view):
        for field, total in (("tracknumber", "tracktotal"), ("discnumber", "disctotal")):
            if field in tags and "/" in tags[field][0]:
                number, _, count = tags[field][0].partition("/")
                tags[field] = [number]
                if count:
                    tags[total] = [count]
    return tags


def write_tags(path: Path, tags: Tags, replace: bool = False) -> None:
    """Записать теги. При ``replace=True`` старые теги удаляются."""
    audio = _open(path)
    if audio.tags is None:
        audio.add_tags()
    elif replace:
        audio.tags.clear()
    view = _view(audio)

    tags = {k: v for k, v in tags.items() if v}
    if _uses_slash_numbers(view):
        tags = dict(tags)
        for field, total in (("tracknumber", "tracktotal"), ("discnumber", "disctotal")):
            count = tags.pop(total, None)
            if field in tags and count:
                tags[field] = [f"{tags[field][0]}/{count[0]}"]

    for key, values in tags.items():
        try:
            view[key] = values
        except (KeyError, ValueError):
            # Поле, которого нет в этом формате (например, isrc в M4A).
            continue
    audio.save()


def fix_tags_encoding(path: Path) -> dict[str, tuple[list[str], list[str]]]:
    """Починить кракозябры во всех текстовых тегах файла.

    Возвращает изменения: ``{поле: (было, стало)}``.
    """
    tags = read_tags(path)
    changes: dict[str, tuple[list[str], list[str]]] = {}
    for key, values in tags.items():
        fixed = [fix_mojibake(v) for v in values]
        if fixed != values:
            changes[key] = (values, fixed)
    if changes:
        write_tags(path, {k: new for k, (_, new) in changes.items()})
    return changes
