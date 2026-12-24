"""Работа со звуком через ffprobe и ffmpeg."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

AUDIO_EXTENSIONS = {
    ".flac",
    ".wav",
    ".aiff",
    ".aif",
    ".ape",
    ".wv",
    ".tta",
    ".m4a",
    ".alac",
    ".mp3",
    ".ogg",
    ".oga",
    ".opus",
    ".aac",
    ".wma",
    ".mpc",
    ".dsf",
    ".dff",
}

# Кодеки без потерь (как их называет ffprobe).
LOSSLESS_CODECS = {"flac", "alac", "ape", "wavpack", "tta", "mlp", "truehd", "wmalossless"}


class AudioError(RuntimeError):
    """ffmpeg или ffprobe не смогли обработать файл."""


@dataclass
class AudioInfo:
    path: Path
    codec: str
    duration: float
    sample_rate: int
    channels: int
    bits: int | None
    format_name: str

    @property
    def lossless(self) -> bool:
        return self.codec in LOSSLESS_CODECS or self.codec.startswith("pcm_")

    @property
    def is_flac(self) -> bool:
        return self.codec == "flac"


def is_audio_file(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    if shutil.which(cmd[0]) is None:
        raise AudioError(f"не найдена программа {cmd[0]}")
    return subprocess.run(cmd, capture_output=True, text=True, errors="replace")


def probe(path: Path) -> AudioInfo:
    result = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            "-select_streams",
            "a:0",
            str(path),
        ]
    )
    if result.returncode != 0:
        raise AudioError(f"{path.name}: ffprobe не смог прочитать файл: {result.stderr.strip()}")
    data = json.loads(result.stdout or "{}")
    streams = data.get("streams") or []
    if not streams:
        raise AudioError(f"{path.name}: нет звуковой дорожки")
    stream, fmt = streams[0], data.get("format", {})
    duration = stream.get("duration") or fmt.get("duration")
    if duration is None:
        raise AudioError(f"{path.name}: неизвестна длительность")
    bits = stream.get("bits_per_raw_sample") or stream.get("bits_per_sample")
    return AudioInfo(
        path=path,
        codec=stream.get("codec_name", ""),
        duration=float(duration),
        sample_rate=int(stream.get("sample_rate") or 0),
        channels=int(stream.get("channels") or 0),
        bits=int(bits) if bits and int(bits) > 0 else None,
        format_name=fmt.get("format_name", ""),
    )


def cut(
    info: AudioInfo,
    start: float,
    end: float | None,
    out: Path,
    flac_compression: int = 8,
) -> None:
    """Вырезать кусок ``[start, end)`` в файл ``out``.

    Lossless режется с точностью до сэмпла и сохраняется в FLAC (это без
    потерь). Lossy режется копированием потока, без перекодирования.
    """
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y"]
    if info.lossless:
        rate = info.sample_rate
        trim = f"atrim=start_sample={round(start * rate)}"
        if end is not None:
            trim += f":end_sample={round(end * rate)}"
        cmd += [
            "-i",
            str(info.path),
            "-map",
            "0:a:0",
            "-map_metadata",
            "-1",
            "-af",
            f"{trim},asetpts=PTS-STARTPTS",
        ]
        cmd += _flac_args(info, flac_compression)
    else:
        cmd += ["-ss", f"{start:.6f}"]
        if end is not None:
            cmd += ["-to", f"{end:.6f}"]
        cmd += ["-i", str(info.path), "-map", "0:a:0", "-map_metadata", "-1", "-c", "copy"]
    cmd.append(str(out))
    result = _run(cmd)
    if result.returncode != 0:
        raise AudioError(f"{info.path.name}: не удалось вырезать трек: {result.stderr.strip()}")


def to_flac(info: AudioInfo, out: Path, flac_compression: int = 8) -> None:
    """Перевести lossless-файл в FLAC без потерь."""
    if not info.lossless:
        raise AudioError(f"{info.path.name}: lossy нельзя переводить в FLAC")
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-y",
        "-i",
        str(info.path),
        "-map",
        "0:a:0",
        "-map_metadata",
        "-1",
        *_flac_args(info, flac_compression),
        str(out),
    ]
    result = _run(cmd)
    if result.returncode != 0:
        raise AudioError(f"{info.path.name}: не удалось перевести в FLAC: {result.stderr.strip()}")


def _flac_args(info: AudioInfo, compression: int) -> list[str]:
    args = ["-c:a", "flac", "-compression_level", str(compression)]
    # Сохраняем разрядность: 24 бита не должны превратиться в 16 и наоборот.
    if info.bits and info.bits > 16:
        args += ["-sample_fmt", "s32", "-bits_per_raw_sample", str(min(info.bits, 24))]
    else:
        args += ["-sample_fmt", "s16"]
    return args


def check_integrity(path: Path, info: AudioInfo | None = None) -> str | None:
    """Проверить, что файл декодируется целиком. Возвращает текст ошибки или ``None``."""
    info = info or probe(path)
    if info.is_flac:
        if shutil.which("flac"):
            result = _run(["flac", "-t", "-s", str(path)])
            if result.returncode != 0:
                return result.stderr.strip() or "flac -t: ошибка"
            return None
        error = _check_flac_md5(path, info)
        if error is not _NO_MD5:
            return error
    result = _run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-f", "null", "-"])
    if result.returncode != 0 or result.stderr.strip():
        return result.stderr.strip() or "ffmpeg: ошибка декодирования"
    return None


_NO_MD5 = "no-md5"


def _check_flac_md5(path: Path, info: AudioInfo) -> str | None:
    """Сверить MD5 раскодированного звука с MD5 из заголовка FLAC.

    Так же проверяет ``flac -t``. ffmpeg сам по себе пропускает испорченные
    кадры в середине файла молча, поэтому без этой сверки порчу не заметить.
    """
    from mutagen.flac import FLAC

    stream = FLAC(path).info
    if not stream.md5_signature:
        return _NO_MD5
    bits = stream.bits_per_sample
    if bits not in (8, 16, 24, 32):
        return _NO_MD5
    codec = {8: "pcm_s8", 16: "pcm_s16le", 24: "pcm_s24le", 32: "pcm_s32le"}[bits]
    result = _run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-c:a",
            codec,
            "-f",
            "hash",
            "-hash",
            "md5",
            "-",
        ]
    )
    if result.returncode != 0:
        return result.stderr.strip() or "ffmpeg: ошибка декодирования"
    actual = result.stdout.strip().partition("=")[2]
    expected = f"{stream.md5_signature:032x}"
    if actual != expected:
        return "MD5 звука не совпадает с записанным в файле: данные повреждены"
    return None
