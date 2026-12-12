"""Командная строка: ``muzikoved <команда>``."""

from __future__ import annotations

import argparse
import logging
import sys
from typing import Sequence

import yaml

from muzikoved import __version__
from muzikoved.config import ConfigError, Settings, load_settings, to_dict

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

    return parser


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
