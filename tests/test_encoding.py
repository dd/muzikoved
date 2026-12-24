import pytest

from muzikoved.prepare.encoding import decode_bytes, fix_mojibake

RUSSIAN = [
    "Кино",
    "Группа крови",
    "Закрой за мной дверь, я ухожу",
    "Ария - Герой асфальта (1987)",
    "Кино - Live",
]


@pytest.mark.parametrize("text", RUSSIAN)
@pytest.mark.parametrize("real", ["cp1251", "utf-8", "koi8-r"])
@pytest.mark.parametrize("misread", ["latin-1", "cp1252"])
def test_fix_mojibake(text, real, misread):
    try:
        broken = text.encode(real).decode(misread)
    except UnicodeDecodeError:
        pytest.skip("такая пара не даёт текста")
    assert fix_mojibake(broken) == text


@pytest.mark.parametrize(
    "text",
    [
        "Björk",
        "Café del Mar",
        "Sigur Rós",
        "Motörhead",
        "Mötley Crüe",
        "naïve",
        "Ó Paradis",
        "Кино",
        "Hello",
        "",
        "Ãœber",
        "AC/DC — «Live»",
    ],
)
def test_leaves_normal_text(text):
    assert fix_mojibake(text) == text


@pytest.mark.parametrize("enc", ["cp1251", "koi8-r", "utf-8", "cp866"])
def test_decode_bytes_russian(enc):
    text, _ = decode_bytes('TITLE "Группа крови"'.encode(enc))
    assert "Группа крови" in text


def test_decode_bytes_western():
    text, enc = decode_bytes('TITLE "Mötley Crüe – Café"'.encode("cp1252"))
    assert "Mötley Crüe – Café" in text


def test_decode_bytes_bom():
    assert decode_bytes("﻿Кино".encode("utf-8")) == ("Кино", "utf-8-sig")
