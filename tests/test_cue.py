import pytest

from muzikoved.prepare.cue import (
    CueError,
    check_against_duration,
    format_time,
    parse_cue,
    parse_time,
)

SAMPLE = """REM GENRE Rock
REM DATE 1988
PERFORMER "Кино"
TITLE "Группа крови"
FILE "CD.wav" WAVE
  TRACK 01 AUDIO
    TITLE "Группа крови"
    INDEX 00 00:00:00
    INDEX 01 00:00:32
  TRACK 02 AUDIO
    TITLE "Закрой за мной дверь, я ухожу"
    PERFORMER "Кино"
    INDEX 01 04:45:10
  TRACK 03 AUDIO
    TITLE "AC\\DC's «track»"
    INDEX 01 08:00:00
"""


def test_parse():
    sheet = parse_cue(SAMPLE)
    assert sheet.performer == "Кино"
    assert sheet.title == "Группа крови"
    assert sheet.genre == "Rock"
    assert sheet.date == "1988"
    assert len(sheet.files) == 1 and sheet.files[0].name == "CD.wav"
    tracks = sheet.tracks
    assert [t.number for t in tracks] == [1, 2, 3]
    assert tracks[0].start == pytest.approx(32 / 75)
    assert tracks[1].start == pytest.approx(4 * 60 + 45 + 10 / 75)
    assert tracks[2].title == "AC\\DC's «track»"


def test_parse_mojibake_titles():
    broken = "Ãðóïïà êðîâè"  # «Группа крови» в CP1251, прочитанная как Latin-1
    sheet = parse_cue(
        f'TITLE "{broken}"\nFILE "a.flac" WAVE\n TRACK 01 AUDIO\n  INDEX 01 00:00:00\n'
    )
    assert sheet.title == "Группа крови"


def test_time_roundtrip():
    assert format_time(parse_time("12:34:56")) == "12:34:56"
    with pytest.raises(CueError):
        parse_time("1:99:00")


def test_check_against_duration():
    f = parse_cue(SAMPLE).files[0]
    check_against_duration(f, 600, 2)
    with pytest.raises(CueError):
        check_against_duration(f, 480.5, 2)


def test_no_tracks():
    with pytest.raises(CueError):
        parse_cue('FILE "a.flac" WAVE\n')
