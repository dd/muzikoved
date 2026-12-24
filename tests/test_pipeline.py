import subprocess
from pathlib import Path

import pytest
from mutagen.id3 import ID3, TALB, TIT2, TPE1

from muzikoved.prepare import audio
from muzikoved.prepare.pipeline import QUARANTINE_NOTE, Status, prepare_album
from muzikoved.prepare.tags import read_tags
from tests.conftest import make_tone, needs_ffmpeg

pytestmark = needs_ffmpeg

FLAC = ["-c:a", "flac"]
MP3 = ["-c:a", "libmp3lame", "-b:a", "128k"]

CUE_TEMPLATE = """REM GENRE "Рок"
REM DATE 1988
PERFORMER "Кино"
TITLE "Группа крови"
FILE "{name}" WAVE
  TRACK 01 AUDIO
    TITLE "Группа крови"
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    TITLE "Закрой за мной дверь, я ухожу"
    INDEX 01 00:04:00
  TRACK 03 AUDIO
    TITLE "Война"
    INDEX 01 00:{third}:00
"""


def make_image(
    folder: Path, name="CD.flac", codec=FLAC, seconds=10.0, cue_name="CD.wav", third="07"
):
    make_tone(folder / name, seconds, codec)
    (folder / "CD.cue").write_bytes(
        CUE_TEMPLATE.format(name=cue_name, third=third).encode("cp1251")
    )
    return folder


def samples(path: Path) -> int:
    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-count_packets",
            "-show_entries",
            "stream=duration_ts",
            "-of",
            "csv=p=0",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return int(out)


def test_split_flac_image_with_cp1251_cue(tmp_path, settings):
    src = make_image(tmp_path / "Kino - Gruppa krovi (1988)")
    before = sorted(p.name for p in src.iterdir())

    r = prepare_album(src, settings)

    assert r.status is Status.READY, r.reason
    assert [t.name for t in r.tracks] == [
        "01 - Группа крови.flac",
        "02 - Закрой за мной дверь, я ухожу.flac",
        "03 - Война.flac",
    ]
    # Исходники не тронуты, образ и CUE во временной папке удалены.
    assert sorted(p.name for p in src.iterdir()) == before
    assert not (r.path / "CD.flac").exists()

    # Разрезано точно по сэмплам: 4 с, 3 с, 3 с при 44100 Гц.
    assert [samples(t) for t in r.tracks] == [4 * 44100, 3 * 44100, 3 * 44100]

    tags = read_tags(r.tracks[1])
    assert tags["title"] == ["Закрой за мной дверь, я ухожу"]
    assert tags["artist"] == ["Кино"]
    assert tags["albumartist"] == ["Кино"]
    assert tags["album"] == ["Группа крови"]
    assert tags["tracknumber"] == ["2"]
    assert tags["tracktotal"] == ["3"]
    assert tags["date"] == ["1988"]
    assert tags["genre"] == ["Рок"]


def test_split_lossy_without_reencoding(tmp_path, settings):
    src = make_image(tmp_path / "album", name="CD.mp3", codec=MP3, cue_name="CD.mp3")
    r = prepare_album(src, settings)
    assert r.status is Status.READY, r.reason
    assert [t.suffix for t in r.tracks] == [".mp3"] * 3
    assert all(audio.probe(t).codec == "mp3" for t in r.tracks)
    assert read_tags(r.tracks[0])["tracknumber"] == ["1"]
    assert read_tags(r.tracks[0])["tracktotal"] == ["3"]


def test_multi_disc(tmp_path, settings):
    src = tmp_path / "album"
    make_image(src / "CD1")
    make_image(src / "CD2")
    r = prepare_album(src, settings)
    assert r.status is Status.READY, r.reason
    assert len(r.tracks) == 6
    assert read_tags(r.tracks[-1])["discnumber"] == ["2"]
    assert read_tags(r.tracks[-1])["disctotal"] == ["2"]


def test_cue_longer_than_file_goes_to_review(tmp_path, settings):
    src = make_image(tmp_path / "album", third="09")  # третий трек начинается на 9 с из 10
    r = prepare_album(src, settings)
    assert r.status is Status.REVIEW
    assert "не подходит" in r.reason
    # CUE во временной папке переведён в UTF-8, чтобы его можно было прочитать.
    assert "Группа крови" in (r.path / "CD.cue").read_text(encoding="utf-8-sig")


def test_single_file_without_cue_goes_to_review(tmp_path, settings):
    settings.prepare.single_file_review_minutes = 0.1  # 6 секунд
    src = tmp_path / "album"
    make_tone(src / "whole album.flac", 10, FLAC)
    r = prepare_album(src, settings)
    assert r.status is Status.REVIEW
    assert "без CUE" in r.reason


def test_mp3_mojibake_tags_fixed(tmp_path, settings):
    src = tmp_path / "album"
    track = make_tone(src / "01.mp3", 2, MP3)
    tags = ID3()
    # Как это делают старые программы: байты CP1251 в поле с кодировкой Latin-1.
    tags.add(TPE1(encoding=0, text="Кино".encode("cp1251").decode("latin-1")))
    tags.add(TIT2(encoding=0, text="Война".encode("cp1251").decode("latin-1")))
    tags.add(TALB(encoding=0, text="Björk"))
    tags.save(track)

    r = prepare_album(src, settings)
    assert r.status is Status.READY, r.reason
    fixed = read_tags(r.tracks[0])
    assert fixed["artist"] == ["Кино"]
    assert fixed["title"] == ["Война"]
    assert fixed["album"] == ["Björk"]
    # Исходный файл не изменился.
    assert ID3(track)["TPE1"].text[0] != "Кино"


def test_wav_converted_to_flac_with_tags(tmp_path, settings):
    src = tmp_path / "album"
    wav = make_tone(src / "01 - Track.wav", 2, ["-c:a", "pcm_s24le"])
    from muzikoved.prepare.tags import write_tags

    write_tags(wav, {"title": ["Песня"], "artist": ["Исполнитель"]})

    r = prepare_album(src, settings)
    assert r.status is Status.READY, r.reason
    assert [t.name for t in r.tracks] == ["01 - Track.flac"]
    info = audio.probe(r.tracks[0])
    assert info.is_flac and info.bits == 24
    assert read_tags(r.tracks[0])["title"] == ["Песня"]


def test_broken_flac_goes_to_quarantine(tmp_path, settings):
    src = tmp_path / "album"
    good = make_tone(src / "01.flac", 5, FLAC)
    data = good.read_bytes()
    good.write_bytes(data[: len(data) // 2] + b"\x00" * 1000 + data[len(data) // 2 + 1000 :])

    r = prepare_album(src, settings)
    assert r.status is Status.QUARANTINE
    assert r.path.parent == settings.paths.quarantine
    assert (r.path / QUARANTINE_NOTE).exists()
    assert not any(settings.paths.work.iterdir())


@pytest.mark.parametrize("command,status", [("false", Status.QUARANTINE), ("true", Status.READY)])
def test_fake_flac_command(tmp_path, settings, command, status):
    settings.prepare.fake_flac_command = command
    src = tmp_path / "album"
    make_tone(src / "01.flac", 2, FLAC)
    assert prepare_album(src, settings).status is status


def test_no_audio(tmp_path, settings):
    src = tmp_path / "album"
    src.mkdir()
    (src / "cover.jpg").write_bytes(b"x")
    assert prepare_album(src, settings).status is Status.REVIEW
