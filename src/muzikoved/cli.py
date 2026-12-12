"""Командная строка: ``muzikoved <команда>``."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Sequence

import yaml

from muzikoved import __version__
from muzikoved.config import ConfigError, Settings, load_settings, to_dict
from muzikoved.prepare.pipeline import Status, prepare_album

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
        help="подготовить альбом: разрезать по CUE, починить теги, проверить файлы",
    )
    prepare_cmd.add_argument("source", nargs="+", help="папка альбома (или файл)")
    prepare_cmd.add_argument("--json", action="store_true", help="вывести результат в JSON")
    prepare_cmd.set_defaults(func=cmd_prepare)

    return parser


STATUS_TEXT = {
    Status.READY: "готов",
    Status.REVIEW: "нужна ручная проверка",
    Status.QUARANTINE: "в карантине",
}


def cmd_prepare(args: argparse.Namespace, settings: Settings) -> int:
    from pathlib import Path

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
    yaml.safe_dump(to_dict(settings), sys.stdout, allow_unicode=True, sort_keys=False)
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
