"""Слои метаданных: MusicBrainz → правила → ручные правки.

В нашей базе лежат исходные значения (слой MusicBrainz), правила жанров и
ручные правки. Итог каждый раз собирается заново и записывается через beets,
поэтому обновление из MusicBrainz не может затереть правку.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from beets.library import Album, Item

from muzikoved.store import Store

ALBUM_FIELDS = ("album", "albumartist", "year", "genres", "label")
TRACK_FIELDS = ("title", "artist", "track", "disc", "genres")
NUMBERS = {"year", "track", "disc"}
# Поля трека, которые приходят от альбома, если у трека нет своей правки.
_FROM_ALBUM = {"genres"}

# Метки в базе beets, по которым правки находят свой альбом и трек.
ALBUM_KEY = "mzk_album"
TRACK_KEY = "mzk_track"


def genre_key(genre: str) -> str:
    """Ключ для сравнения жанров: «Punk-Rock», «punk rock» и «punkrock» совпадают."""
    return re.sub(r"[\W_]+", "", genre).casefold()


def apply_genre_rules(genres: list[str], rules: dict[str, str]) -> list[str]:
    """Заменить жанры по правилам и убрать повторы. Пустая замена удаляет жанр."""
    result: dict[str, str] = {}
    for genre in genres:
        genre = rules.get(genre_key(genre), genre).strip()
        if genre:
            result.setdefault(genre_key(genre), genre)
    return list(result.values())


def _get(model: Album | Item, field: str) -> Any:
    value = model.get(field)
    return list(value or []) if field == "genres" else value


class Layers:
    def __init__(self, store: Store):
        self.store = store

    def adopt(self, album: Album, inherit_from: dict[str, Any] | None = None) -> None:
        """Пометить альбом и треки, чтобы правки могли на них ссылаться.

        ``inherit_from`` — метки заменённого альбома: его правки переходят к новому.
        """
        old = inherit_from or {}
        album[ALBUM_KEY] = album.get(ALBUM_KEY) or old.get("album") or uuid.uuid4().hex
        album.store()
        for item in album.items():
            if not item.get(TRACK_KEY):
                position = old.get("tracks", {}).get((item.disc, item.track))
                item[TRACK_KEY] = position or uuid.uuid4().hex
                item.store()

    @staticmethod
    def keys(album: Album) -> dict[str, Any]:
        return {
            "album": album.get(ALBUM_KEY),
            "tracks": {(i.disc, i.track): i.get(TRACK_KEY) for i in album.items()},
        }

    def snapshot(self, album: Album) -> None:
        """Запомнить текущие значения как слой MusicBrainz."""
        for field in ALBUM_FIELDS:
            self.store.set_field("base", album[ALBUM_KEY], field, _get(album, field))
        for item in album.items():
            for field in TRACK_FIELDS:
                if field not in _FROM_ALBUM:
                    self.store.set_field("base", item[TRACK_KEY], field, _get(item, field))

    def restore_base(self, album: Album) -> None:
        """Вернуть в базу beets значения MusicBrainz. Файлы не меняются."""
        album.update(self.store.fields("base", album[ALBUM_KEY]))
        album.store()
        for item in album.items():
            item.update(self.store.fields("base", item[TRACK_KEY]))
            item.store()

    def _final(self, owner: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        values = self.store.fields("base", owner) | (extra or {})
        if "genres" in values:
            values["genres"] = apply_genre_rules(values["genres"], self.store.genre_rules())
        return values | self.store.fields("overrides", owner)

    def plan(self, album: Album) -> list[dict[str, Any]]:
        """Что изменится, если применить слои: список «было → стало»."""
        changes = []

        def compare(kind: str, model: Album | Item, final: dict[str, Any], name: str) -> None:
            for field, new in final.items():
                old = _get(model, field)
                if old != new:
                    changes.append(
                        {
                            "kind": kind,
                            "id": model.id,
                            "name": name,
                            "field": field,
                            "old": old,
                            "new": new,
                        }
                    )

        final = self._final(album[ALBUM_KEY])
        compare("album", album, final, album.album)
        for item in album.items():
            values = self._final(item[TRACK_KEY], {"genres": final["genres"]})
            compare("track", item, values, item.title)
        return changes

    def apply(self, album: Album) -> int:
        """Собрать итоговые значения и записать их в базу beets и в файлы.

        Возвращает число изменённых файлов. Файлы не переименовываются.
        """
        final = self._final(album[ALBUM_KEY])
        before = {i.id: {f: _get(i, f) for f in self._written()} for i in album.items()}
        album.update(final)
        album.store()
        changed = 0
        for item in album.items():
            item.update(self._final(item[TRACK_KEY], {"genres": final["genres"]}))
            item.store()
            if {f: _get(item, f) for f in self._written()} != before[item.id]:
                item.write()
                item.store()
                changed += 1
        return changed

    @staticmethod
    def _written() -> set[str]:
        return set(ALBUM_FIELDS) | set(TRACK_FIELDS)

    def override(self, model: Album | Item, field: str, value: Any) -> None:
        """Записать ручную правку. ``None`` убирает её и возвращает нижний слой."""
        is_album = isinstance(model, Album)
        allowed = ALBUM_FIELDS if is_album else TRACK_FIELDS
        if field not in allowed:
            raise ValueError(f"поле «{field}» нельзя править, доступны: {', '.join(allowed)}")
        owner = model[ALBUM_KEY if is_album else TRACK_KEY]
        if value is None:
            self.store.delete_field("overrides", owner, field)
            return
        if field == "genres":
            parts = value.split(";") if isinstance(value, str) else value
            value = [g.strip() for g in parts if g.strip()]
        elif field in NUMBERS:
            value = int(value)
        self.store.set_field("overrides", owner, field, value)
