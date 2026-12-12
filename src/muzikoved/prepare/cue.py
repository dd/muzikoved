"""Чтение CUE-файлов.

CUE описывает, где в одном большом файле начинается каждый трек.
Время в CUE задаётся как ``ММ:СС:КК``, где КК — кадры CD (75 кадров в секунду).
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path

from muzikoved.prepare.encoding import decode_bytes, fix_mojibake

CD_FRAMES_PER_SECOND = 75


class CueError(ValueError):
    """CUE нельзя разобрать или он не подходит к файлу."""


@dataclass
class CueTrack:
    number: int
    start: float
    """Начало трека в секундах (INDEX 01)."""
    title: str = ""
    performer: str = ""
    songwriter: str = ""
    isrc: str = ""


@dataclass
class CueFile:
    name: str
    tracks: list[CueTrack] = field(default_factory=list)


@dataclass
class CueSheet:
    title: str = ""
    performer: str = ""
    genre: str = ""
    date: str = ""
    disc_id: str = ""
    files: list[CueFile] = field(default_factory=list)
    encoding: str = "utf-8"
    """Кодировка, в которой был записан исходный CUE."""

    @property
    def tracks(self) -> list[CueTrack]:
        return [t for f in self.files for t in f.tracks]


def parse_time(value: str) -> float:
    match = re.fullmatch(r"(\d+):(\d{1,2}):(\d{1,2})", value.strip())
    if not match:
        raise CueError(f"неверное время в CUE: {value!r}")
    minutes, seconds, frames = (int(x) for x in match.groups())
    if seconds >= 60 or frames >= CD_FRAMES_PER_SECOND:
        raise CueError(f"неверное время в CUE: {value!r}")
    return minutes * 60 + seconds + frames / CD_FRAMES_PER_SECOND


def read_cue(path: Path) -> CueSheet:
    """Прочитать CUE в любой распространённой кодировке."""
    text, encoding = decode_bytes(path.read_bytes())
    sheet = parse_cue(text)
    sheet.encoding = encoding
    return sheet


def parse_cue(text: str) -> CueSheet:
    sheet = CueSheet()
    current_file: CueFile | None = None
    track: CueTrack | None = None

    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        try:
            parts = _split(line)
        except ValueError:
            # Незакрытая кавычка: берём всё после команды как есть.
            command, _, rest = line.partition(" ")
            parts = [command, rest.strip().strip('"')]
        if not parts:
            continue
        command = parts[0].upper()
        args = parts[1:]

        if command == "REM" and len(args) >= 2:
            key, value = args[0].upper(), " ".join(args[1:])
            if track is None:
                if key == "GENRE":
                    sheet.genre = _clean(value)
                elif key == "DATE":
                    sheet.date = value
                elif key == "DISCID":
                    sheet.disc_id = value
        elif command == "FILE" and args:
            current_file = CueFile(name=args[0])
            sheet.files.append(current_file)
            track = None
        elif command == "TRACK" and args:
            if current_file is None:
                raise CueError(f"строка {lineno}: TRACK до FILE")
            try:
                number = int(args[0])
            except ValueError:
                raise CueError(f"строка {lineno}: неверный номер трека") from None
            audio = len(args) < 2 or args[1].upper() == "AUDIO"
            track = CueTrack(number=number, start=-1.0)
            if audio:
                current_file.tracks.append(track)
        elif command == "INDEX" and len(args) >= 2 and track is not None:
            if args[0] == "01":
                track.start = parse_time(args[1])
        elif command in ("TITLE", "PERFORMER", "SONGWRITER") and args:
            value = _clean(" ".join(args))
            attr = command.lower()
            if track is None:
                if attr != "songwriter":
                    setattr(sheet, attr, value)
            else:
                setattr(track, attr, value)
        elif command == "ISRC" and args and track is not None:
            track.isrc = args[0]

    for f in sheet.files:
        for t in f.tracks:
            if t.start < 0:
                raise CueError(f"у трека {t.number} нет INDEX 01")
    if not sheet.tracks:
        raise CueError("в CUE нет аудиотреков")
    return sheet


def _split(line: str) -> list[str]:
    """Разбить строку CUE на слова. Кавычки только двойные, без экранирования."""
    lexer = shlex.shlex(line, posix=True)
    lexer.whitespace_split = True
    lexer.quotes = '"'
    lexer.escape = ""
    lexer.commenters = ""
    return list(lexer)


def _clean(value: str) -> str:
    return fix_mojibake(value.strip())


def check_against_duration(cue_file: CueFile, duration: float, min_last_track: float) -> None:
    """Проверить, что разметка CUE подходит к файлу длиной ``duration`` секунд.

    Начала треков должны идти по возрастанию, а последний трек должен
    начинаться хотя бы за ``min_last_track`` секунд до конца файла.
    Иначе CUE, скорее всего, от другого издания.
    """
    starts = [t.start for t in cue_file.tracks]
    for prev, cur in zip(starts, starts[1:]):
        if cur <= prev:
            raise CueError("начала треков в CUE идут не по порядку")
    if starts[-1] + min_last_track > duration:
        raise CueError(
            f"последний трек начинается на {starts[-1]:.1f} с, "
            f"а файл длится {duration:.1f} с: CUE не подходит к файлу"
        )


def format_time(seconds: float) -> str:
    frames = round(seconds * CD_FRAMES_PER_SECOND)
    minutes, frames = divmod(frames, 60 * CD_FRAMES_PER_SECOND)
    secs, frames = divmod(frames, CD_FRAMES_PER_SECOND)
    return f"{minutes:02d}:{secs:02d}:{frames:02d}"


def write_cue(sheet: CueSheet, path: Path) -> None:
    """Сохранить CUE в UTF-8 (с BOM, его понимает большинство программ)."""
    lines: list[str] = []
    if sheet.genre:
        lines.append(f'REM GENRE "{sheet.genre}"')
    if sheet.date:
        lines.append(f"REM DATE {sheet.date}")
    if sheet.disc_id:
        lines.append(f"REM DISCID {sheet.disc_id}")
    if sheet.performer:
        lines.append(f'PERFORMER "{sheet.performer}"')
    if sheet.title:
        lines.append(f'TITLE "{sheet.title}"')
    for f in sheet.files:
        lines.append(f'FILE "{f.name}" WAVE')
        for t in f.tracks:
            lines.append(f"  TRACK {t.number:02d} AUDIO")
            if t.title:
                lines.append(f'    TITLE "{t.title}"')
            if t.performer:
                lines.append(f'    PERFORMER "{t.performer}"')
            if t.isrc:
                lines.append(f"    ISRC {t.isrc}")
            lines.append(f"    INDEX 01 {format_time(t.start)}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
