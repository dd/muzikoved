"""Настройки сервиса.

Порядок, в котором значения перекрывают друг друга:
значения по умолчанию → YAML-файл → переменные окружения.

Переменная окружения строится как ``MUZIKOVED_<РАЗДЕЛ>__<КЛЮЧ>``,
например ``MUZIKOVED_PATHS__LIBRARY=/music``.
Путь к YAML-файлу берётся из ``--config`` или ``MUZIKOVED_CONFIG``. Если он не
задан, читается ``/config/config.yaml``, когда такой файл есть.
"""

from __future__ import annotations

import dataclasses
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, get_type_hints

import yaml

ENV_PREFIX = "MUZIKOVED_"
CONFIG_ENV = "MUZIKOVED_CONFIG"
DEFAULT_CONFIG = Path("/config/config.yaml")


class ConfigError(ValueError):
    """Ошибка в настройках."""


@dataclass
class Paths:
    """Папки сервиса. Подробнее — раздел «Папки» в README."""

    downloads: Path = Path("/downloads")
    """Исходные скачанные файлы. Сервис только читает."""
    inbox: Path = Path("/inbox")
    """Альбомы, скачанные не через Lidarr."""
    work: Path = Path("/work")
    """Временные копии альбомов на время подготовки."""
    quarantine: Path = Path("/quarantine")
    """Битые файлы и поддельный FLAC."""
    library: Path = Path("/library")
    """Готовая библиотека. Пишет только beets."""
    data: Path = Path("/data")
    """База сервиса и база beets."""


@dataclass
class Prepare:
    """Правила подготовки файлов."""

    cue_length_tolerance: float = 2.0
    """Насколько (в секундах) CUE может не совпадать с длиной файла."""
    convert_to_flac: bool = True
    """Конвертировать lossless, который не FLAC (WAV, APE, WavPack, ALAC), в FLAC."""
    flac_compression: int = 8
    """Уровень сжатия FLAC при разрезке и конвертации (0–12)."""
    single_file_review_minutes: float = 20.0
    """Если CUE нет и все файлы длиннее этого, альбом идёт в ручную проверку:
    скорее всего, это целый альбом одним файлом."""
    fake_flac_command: str = ""
    """Внешняя проверка на поддельный FLAC, например ``fakeflac {file}``.
    Код выхода 0 — настоящий, 1 — поддельный, другой — проверка не удалась.
    Пусто — не проверять."""
    keep_work_dir: bool = False
    """Не удалять временную папку после обработки (для отладки)."""


@dataclass
class Match:
    """Условия автоматического импорта."""

    max_length_diff: float = 15.0
    """Насколько (в секундах) трек может отличаться по длительности от релиза."""


@dataclass
class Lidarr:
    """Связь с Lidarr. Необязательна: без адреса сервис работает сам по себе."""

    url: str = ""
    """Адрес Lidarr, например ``http://lidarr:8686``. Пусто — не использовать."""
    api_key: str = ""
    downloads_path: str = ""
    """Как Lidarr видит папку загрузок. Пусто — так же, как сервис."""
    library_path: str = ""
    """Как Lidarr видит библиотеку. Пусто — так же, как сервис."""


@dataclass
class Server:
    """Постоянно работающий сервис."""

    host: str = "0.0.0.0"
    port: int = 8790
    webhook_password: str = ""
    """Пароль вебхука Lidarr (поле Password, имя пользователя любое), латиницей."""
    poll_seconds: float = 60.0
    """Как часто проверять «Входящие» и загрузки Lidarr."""


@dataclass
class Settings:
    paths: Paths = field(default_factory=Paths)
    prepare: Prepare = field(default_factory=Prepare)
    match: Match = field(default_factory=Match)
    lidarr: Lidarr = field(default_factory=Lidarr)
    server: Server = field(default_factory=Server)


def load_settings(
    config_file: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> Settings:
    """Собрать настройки из значений по умолчанию, YAML-файла и окружения."""
    env = os.environ if env is None else env
    settings = Settings()

    path = config_file or env.get(CONFIG_ENV)
    if not path and DEFAULT_CONFIG.is_file():
        path = DEFAULT_CONFIG
    if path:
        path = Path(path)
        if not path.is_file():
            raise ConfigError(f"Файл настроек не найден: {path}")
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            raise ConfigError(f"{path}: ожидался словарь разделов")
        _apply_mapping(settings, data, source=str(path))

    _apply_env(settings, env)
    return settings


def _apply_mapping(settings: Settings, data: Mapping[str, Any], source: str) -> None:
    for section_name, values in data.items():
        section = _section(settings, section_name, source)
        if not isinstance(values, dict):
            raise ConfigError(f"{source}: раздел «{section_name}» должен быть словарём")
        for key, value in values.items():
            _set(section, key, value, f"{source}: {section_name}.{key}")


def _apply_env(settings: Settings, env: Mapping[str, str]) -> None:
    for name, value in env.items():
        if not name.startswith(ENV_PREFIX) or name == CONFIG_ENV:
            continue
        rest = name[len(ENV_PREFIX) :]
        if "__" not in rest:
            continue
        section_name, key = (part.lower() for part in rest.split("__", 1))
        section = _section(settings, section_name, name)
        _set(section, key, value, name)


def _section(settings: Settings, name: str, source: str) -> Any:
    if name not in {f.name for f in dataclasses.fields(settings)}:
        raise ConfigError(f"{source}: неизвестный раздел «{name}»")
    return getattr(settings, name)


def _set(section: Any, key: str, value: Any, source: str) -> None:
    hints = get_type_hints(type(section))
    if key not in {f.name for f in dataclasses.fields(section)}:
        raise ConfigError(f"{source}: неизвестный параметр «{key}»")
    try:
        setattr(section, key, _coerce(value, hints[key]))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{source}: {exc}") from None


def _coerce(value: Any, type_: Any) -> Any:
    if type_ is bool:
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text in {"1", "true", "yes", "on", "да"}:
            return True
        if text in {"0", "false", "no", "off", "нет"}:
            return False
        raise ValueError(f"ожидалось да/нет, получено «{value}»")
    if type_ is Path:
        return Path(str(value)).expanduser()
    if type_ in (int, float, str):
        return type_(value)
    return value


def to_dict(settings: Settings) -> dict[str, Any]:
    """Настройки в виде словаря (для вывода и отладки)."""

    def convert(obj: Any) -> Any:
        if isinstance(obj, Path):
            return str(obj)
        if isinstance(obj, dict):
            return {k: convert(v) for k, v in obj.items()}
        return obj

    return convert(dataclasses.asdict(settings))
