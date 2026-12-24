"""Командная строка: ``muzikoved <команда>``."""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from muzikoved import __version__
from muzikoved.config import ConfigError, Settings, load_settings, to_dict
from muzikoved.prepare.pipeline import Status, prepare_album

if TYPE_CHECKING:
    from muzikoved.service import Service

log = logging.getLogger("muzikoved")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="muzikoved",
        description="Обработка музыки после скачивания.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "-c", "--config", help="YAML-файл настроек (по умолчанию $MUZIKOVED_CONFIG)"
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="подробный вывод")

    commands = parser.add_subparsers(dest="command", required=True, metavar="КОМАНДА")

    config_cmd = commands.add_parser("config", help="показать итоговые настройки")
    config_cmd.set_defaults(func=cmd_config)

    prepare_cmd = commands.add_parser(
        "prepare",
        help="только подготовить альбом: разрезать, починить теги, проверить файлы",
    )
    prepare_cmd.add_argument("source", nargs="+", help="папка альбома (или файл)")
    prepare_cmd.add_argument("--json", action="store_true", help="вывести результат в JSON")
    prepare_cmd.set_defaults(func=cmd_prepare)

    import_cmd = commands.add_parser("import", help="провести альбом до библиотеки")
    import_cmd.add_argument("source", nargs="+", help="папка альбома (или файл)")
    import_cmd.set_defaults(func=with_service(cmd_import))

    serve_cmd = commands.add_parser(
        "serve", help="работать постоянно: «Входящие», Lidarr, фоновая обработка"
    )
    serve_cmd.set_defaults(func=with_service(cmd_serve))

    tasks_cmd = commands.add_parser("tasks", help="альбомы, которые ждут решения")
    tasks_cmd.set_defaults(func=with_service(cmd_tasks))

    resolve_cmd = commands.add_parser("resolve", help="принять решение по альбому")
    resolve_cmd.add_argument("job", type=int, help="номер из команды tasks")
    what = resolve_cmd.add_mutually_exclusive_group()
    what.add_argument("--release", default="", help="ссылка на релиз MusicBrainz или его MBID")
    what.add_argument("--as-is", action="store_true", help="импортировать без релиза")
    what.add_argument("--dismiss", action="store_true", help="закрыть без импорта")
    resolve_cmd.add_argument(
        "--duplicate", choices=["replace", "keep"], default="", help="заменить старый или оставить"
    )
    resolve_cmd.set_defaults(func=with_service(cmd_resolve))

    events_cmd = commands.add_parser("events", help="журнал событий")
    events_cmd.add_argument("-n", type=int, default=30, help="сколько последних показать")
    events_cmd.set_defaults(func=with_service(cmd_events))

    albums_cmd = commands.add_parser("albums", help="альбомы библиотеки и их номера")
    albums_cmd.set_defaults(func=with_service(cmd_albums))

    set_cmd = commands.add_parser("set", help="исправить поле альбома или трека")
    set_cmd.add_argument("album", type=int, help="номер альбома")
    set_cmd.add_argument("field", help="поле, например title или genres")
    set_cmd.add_argument("value", nargs="?", help="значение; жанры через «;»")
    set_cmd.add_argument("--track", type=int, help="номер трека, если правка только для него")
    set_cmd.add_argument("--disc", type=int, default=1, help="номер диска для --track")
    set_cmd.add_argument("--reset", action="store_true", help="убрать правку")
    set_cmd.set_defaults(func=with_service(cmd_set))

    refresh_cmd = commands.add_parser("refresh", help="обновить альбом из MusicBrainz")
    refresh_cmd.add_argument("album", type=int, help="номер альбома")
    refresh_cmd.set_defaults(func=with_service(cmd_refresh))

    genre_cmd = commands.add_parser("genre", help="слить один жанр с другим во всей библиотеке")
    genre_cmd.add_argument("source", help="какой жанр заменить")
    genre_cmd.add_argument("target", help="на какой; пустая строка удаляет жанр")
    genre_cmd.set_defaults(func=with_service(cmd_genre))

    return parser


JOB_TEXT = {
    "queued": "в очереди",
    "processing": "обрабатывается",
    "imported": "в библиотеке",
    "review": "нужно решение",
    "quarantine": "в карантине",
    "failed": "сбой",
    "dismissed": "закрыт без импорта",
}

STATUS_TEXT = {
    Status.READY: "готов",
    Status.REVIEW: "нужна ручная проверка",
    Status.QUARANTINE: "в карантине",
}


def with_service(func: Callable[..., int]) -> Callable[..., int]:
    """Команда, которой нужны база и библиотека."""

    def run(args: argparse.Namespace, settings: Settings) -> int:
        # beets загружается заметное время, поэтому только когда он нужен.
        from muzikoved.service import Service

        try:
            return func(args, Service(settings))
        except (LookupError, ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
            print(f"Ошибка: {exc}", file=sys.stderr)
            return 1

    return run


def _print_job(job: dict[str, Any]) -> None:
    print(f"{job['id']}. {Path(job['source']).name}: {JOB_TEXT.get(job['status'], job['status'])}")
    if job["reason"]:
        print(f"   {job['reason']}")
    if job["status"] == "review":
        for c in job["candidates"][:5]:
            details = ", ".join(str(c[k]) for k in ("year", "country", "media") if c[k])
            print(
                f"   {c['similarity']}% {c['artist']} — {c['album']} ({details},"
                f" треков: {c['tracks']}) {c['url']}"
            )


def cmd_import(args: argparse.Namespace, service: Service) -> int:
    code = 0
    for source in args.source:
        path = Path(source).resolve()
        if not path.exists():
            print(f"Не найдено: {source}", file=sys.stderr)
            return 1
        job = service.process(service.add(path))
        _print_job(job)
        if job["status"] != "imported":
            code = 3
    return code


def cmd_serve(args: argparse.Namespace, service: Service) -> int:
    from muzikoved.server import serve

    serve(service)
    return 0


def cmd_tasks(args: argparse.Namespace, service: Service) -> int:
    from muzikoved.service import ATTENTION

    jobs = service.store.jobs(*ATTENTION)
    for job in jobs:
        _print_job(job)
    if not jobs:
        print("Ничего не ждёт решения.")
    return 0


def cmd_resolve(args: argparse.Namespace, service: Service) -> int:
    if args.dismiss:
        service.dismiss(args.job)
    else:
        service.resolve(args.job, args.release, args.as_is, args.duplicate)
    _print_job(service.store.job(args.job))
    return 0


def cmd_events(args: argparse.Namespace, service: Service) -> int:
    for event in reversed(service.store.events(args.n)):
        job = f" [{event['job_id']}]" if event["job_id"] else ""
        print(f"{event['created']}{job} {event['message']}")
    return 0


def cmd_albums(args: argparse.Namespace, service: Service) -> int:
    for album in service.library.lib.albums():
        genres = "; ".join(album.genres or [])
        print(f"{album.id}. {album.albumartist} — {album.album} ({album.year or '?'}) [{genres}]")
    return 0


def cmd_set(args: argparse.Namespace, service: Service) -> int:
    album = service.library.album(args.album)
    model = album
    if args.track is not None:
        place = (args.disc, args.track)
        model = next((i for i in album.items() if (i.disc or 1, i.track) == place), None)
        if model is None:
            raise LookupError(f"в альбоме нет трека {args.track} на диске {args.disc}")
    if args.value is None and not args.reset:
        raise ValueError("укажите значение или --reset")
    layers = service.library.layers
    layers.override(model, args.field, None if args.reset else args.value)
    print(f"Изменено файлов: {layers.apply(album)}")
    return 0


def cmd_refresh(args: argparse.Namespace, service: Service) -> int:
    print(f"Изменено файлов: {service.library.refresh(args.album)}")
    return 0


def cmd_genre(args: argparse.Namespace, service: Service) -> int:
    print(f"Изменено файлов: {service.add_genre_rule(args.source, args.target)}")
    return 0


def cmd_prepare(args: argparse.Namespace, settings: Settings) -> int:
    results = []
    for source in args.source:
        try:
            results.append(prepare_album(Path(source), settings))
        except FileNotFoundError:
            print(f"Не найдено: {source}", file=sys.stderr)
            return 1
    if args.json:
        json.dump([r.to_dict() for r in results], sys.stdout, ensure_ascii=False, indent=2)
        print()
    else:
        for r in results:
            print(f"{r.source.name}: {STATUS_TEXT[r.status]}")
            if r.reason:
                print(f"  причина: {r.reason}")
            for step in r.steps:
                print(f"  • {step}")
            print(f"  папка: {r.path}")
            for t in r.tracks:
                print(f"    {t.relative_to(r.path)}")
    return 0 if all(r.status is Status.READY for r in results) else 3


def cmd_config(args: argparse.Namespace, settings: Settings) -> int:
    values = to_dict(settings)
    for section, key in (("lidarr", "api_key"), ("server", "webhook_password")):
        if values[section][key]:
            values[section][key] = "***"
    yaml.safe_dump(values, sys.stdout, allow_unicode=True, sort_keys=False)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )
    try:
        settings = load_settings(args.config)
    except ConfigError as exc:
        print(f"Ошибка настроек: {exc}", file=sys.stderr)
        return 2
    return args.func(args, settings)
