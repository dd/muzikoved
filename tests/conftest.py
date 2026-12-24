import shutil
import subprocess
from pathlib import Path

import pytest

from muzikoved.config import Settings

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="нужен ffmpeg")


def make_tone(
    path: Path, seconds: float, codec_args: list[str] | None = None, rate: int = 44100
) -> Path:
    """Сгенерировать тестовый звук: синус, меняющий частоту, чтобы было что сжимать."""
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:sample_rate={rate}:duration={seconds}",
        "-ac",
        "2",
        *(codec_args or []),
        str(path),
    ]
    subprocess.run(cmd, check=True)
    return path


@pytest.fixture
def settings(tmp_path) -> Settings:
    s = Settings()
    s.paths.work = tmp_path / "work"
    s.paths.quarantine = tmp_path / "quarantine"
    s.paths.library = tmp_path / "library"
    s.paths.data = tmp_path / "data"
    s.prepare.flac_compression = 0
    return s
