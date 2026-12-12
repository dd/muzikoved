"""Починка кракозябр в тексте тегов и CUE.

Типичный случай: байты в CP1251 прочитаны как Latin-1 (``Êèíî`` вместо ``Кино``).
Бывают и другие пары: UTF-8 как Latin-1 (``ÐšÐ¸Ð½Ð¾``), KOI8-R как Latin-1.

Подход простой: пробуем каждую пару «как прочитали → как было на самом деле»
и оставляем результат, только если он стал осмысленной кириллицей.
"""

from __future__ import annotations

import re

# Как текст могли ошибочно прочитать.
_MISREAD_AS = ("latin-1", "cp1252")
# В какой кодировке он был на самом деле.
_REAL_ENCODINGS = ("utf-8", "cp1251", "koi8-r")
# В каких кодировках обычно лежат CUE-файлы.
CUE_ENCODINGS = ("utf-8", "cp1251", "koi8-r", "cp866", "cp1252", "latin-1")

_CYRILLIC = re.compile(r"[А-Яа-яЁё]")
_WORD = re.compile(r"[^\W\d_]+")
_OK_SYMBOLS = set("«»„“”‘’—–…№°•·×\u00a0")


def is_cyrillic(ch: str) -> bool:
    return bool(_CYRILLIC.fullmatch(ch))


def text_score(text: str) -> float:
    """Насколько текст похож на нормальный (больше — лучше, максимум 1).

    Штрафует символы, которые в названиях не встречаются (псевдографика,
    управляющие), слова со странным регистром вроде ``йХМН`` (так выглядит
    KOI8-R, прочитанная как CP1251) и слова, где кириллица смешана с
    латиницей (``Cafй``).
    """
    letters = [c for c in text if c.isalpha()]
    junk = sum(1 for c in text if _is_junk(c))
    if not letters and not junk:
        return 0.0
    good = sum(1 for c in letters if is_cyrillic(c) or _is_latin(c))
    score = good / (len(letters) + junk)

    words = _WORD.findall(text)
    if words:
        odd = sum(1 for w in words if not _normal_case(w) or _mixed_script(w))
        score -= 0.5 * odd / len(words)
    return score


def _is_latin(ch: str) -> bool:
    return ch.isascii() or "\u00c0" <= ch <= "\u024f"


def _is_junk(ch: str) -> bool:
    if ch.isascii() or ch.isalpha() or ch in _OK_SYMBOLS:
        return False
    return True


def _mixed_script(word: str) -> bool:
    has_cyr = any(is_cyrillic(c) for c in word)
    has_lat = any(c.isalpha() and _is_latin(c) for c in word)
    return has_cyr and has_lat


def _normal_case(word: str) -> bool:
    return word.islower() or word.isupper() or (word[0].isupper() and word[1:].islower())


def _looks_broken(text: str) -> bool:
    """Похож ли текст на кракозябры, а не на обычный текст с диакритикой.

    В кракозябрах почти все буквы слова не-ASCII (``Êèíî``), а в обычном
    тексте это отдельные буквы среди латиницы (``Björk``, ``Café``).
    """
    total = non_ascii = 0
    for word in text.split():
        bad = sum(1 for c in word if not c.isascii())
        if bad:
            total += len(word)
            non_ascii += bad
    return non_ascii >= 2 and non_ascii / total >= 0.6


def fix_mojibake(text: str) -> str:
    """Вернуть исправленный текст или исходный, если исправлять нечего."""
    if not text or text.isascii() or _CYRILLIC.search(text):
        return text
    if not _looks_broken(text):
        return text

    # Исходный текст уже признан кракозябрами, сравниваем только кандидатов.
    best, best_score = text, float("-inf")
    for misread in _MISREAD_AS:
        try:
            raw = text.encode(misread)
        except UnicodeEncodeError:
            continue
        for real in _REAL_ENCODINGS:
            try:
                candidate = raw.decode(real)
            except UnicodeDecodeError:
                continue
            if not _CYRILLIC.search(candidate):
                continue
            score = text_score(candidate)
            if score > best_score:
                best, best_score = candidate, score
    # Оставляем результат, только если он действительно стал «чистым».
    return best if best is not text and best_score >= 0.9 else text


def decode_bytes(data: bytes, encodings: tuple[str, ...] = CUE_ENCODINGS) -> tuple[str, str]:
    """Декодировать байты, выбрав самую правдоподобную кодировку.

    Возвращает ``(текст, кодировка)``.
    """
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8"), "utf-8-sig"

    best: tuple[float, str, str] | None = None
    for enc in encodings:
        try:
            text = data.decode(enc)
        except UnicodeDecodeError:
            continue
        # Случайные байты редко оказываются корректным UTF-8, поэтому ему бонус.
        # Остальным чуть больше доверяем по порядку: CP1251 встречается чаще всего.
        bonus = 0.05 if enc == "utf-8" else -0.001 * encodings.index(enc)
        score = text_score(text) + bonus
        if best is None or score > best[0]:
            best = (score, text, enc)
    if best is None:
        return data.decode("latin-1"), "latin-1"
    return best[1], best[2]
