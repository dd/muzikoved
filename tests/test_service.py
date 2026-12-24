"""Очередь, «Входящие» и загрузки Lidarr. beets и Lidarr подменены."""

import pytest
from tests.conftest import make_tone, needs_ffmpeg
from fastapi.testclient import TestClient

from muzikoved import service as service_module
from muzikoved.library import ImportOutcome, MetadataUnavailable
from muzikoved.lidarr import LidarrClient, LidarrError
from muzikoved.server import create_app
from muzikoved.service import Service

GRAB = {
    "eventType": "Grab",
    "downloadId": "ABC",
    "artist": {"id": 1, "path": "/music/Группа"},
    "albums": [{"id": 5, "mbId": "group"}],
    "release": {"releaseTitle": "Альбом"},
}


class FakeLidarr:
    def __init__(self, client: LidarrClient):
        self.to_local = client.to_local
        self.artist_dir = client.artist_dir
        self.queue: set[str] = {"ABC"}
        self.files: list[dict] | None = None
        self.failed = False

    def queue_ids(self):
        return self.queue

    def download_files(self, download_id):
        return self.files

    def has_failed(self, download_id):
        return self.failed


@pytest.fixture
def service(settings, tmp_path) -> Service:
    settings.paths.downloads = tmp_path / "downloads"
    settings.paths.inbox = tmp_path / "inbox"
    settings.paths.downloads.mkdir()
    settings.paths.inbox.mkdir()
    settings.lidarr.url = "http://lidarr"
    settings.lidarr.downloads_path = "/dl"
    settings.lidarr.library_path = "/music"
    settings.server.webhook_password = "parol"
    s = Service(settings)
    s.lidarr = FakeLidarr(s.lidarr)
    return s


def last_event(service):
    return service.store.events(1)[0]["type"]


def put_download(service, *names):
    for name in names:
        path = service.settings.paths.downloads / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    service.lidarr.files = [
        {"path": f"/dl/{n}", "size": 1, "quality": {"quality": {"id": 6}}} for n in names
    ]


def test_webhook_needs_password(service):
    client = TestClient(create_app(service, start_worker=False))
    assert client.post("/webhook/lidarr", json=GRAB).status_code == 401
    assert client.post("/webhook/lidarr", json=GRAB, auth=("x", "net")).status_code == 401
    answer = client.post("/webhook/lidarr", json=GRAB, auth=("x".encode(), "parol".encode()))
    assert answer.json() == {"accepted": True}
    other = client.post(
        "/webhook/lidarr", json={"eventType": "Test"}, auth=("x".encode(), "parol".encode())
    )
    assert other.json() == {"accepted": False}
    assert [d["download_id"] for d in service.store.waiting_downloads()] == ["ABC"]
    assert client.get("/health").json()["status"] == "ok"


def test_download_is_taken_when_complete_and_stable(service):
    service.on_webhook(GRAB)
    service.check_downloads()  # ещё качается
    assert service.store.jobs() == []

    service.lidarr.queue = set()
    put_download(service, "Альбом/CD1/1.flac", "Альбом/CD2/1.flac")
    service.check_downloads()  # файлы увидели впервые
    assert service.store.jobs() == []
    service.check_downloads()
    (job,) = service.store.jobs()
    assert job["source"] == str(service.settings.paths.downloads / "Альбом")
    assert job["lidarr"]["album_id"] == 5
    assert job["lidarr"]["release_group"] == "group"
    assert service.store.waiting_downloads() == []


def test_shared_folder_is_never_taken_whole(service):
    service.on_webhook(GRAB)
    service.lidarr.queue = set()
    put_download(service, "lidarr/чужое.flac")
    put_download(service, "lidarr/a.flac", "lidarr/b.flac")
    service.check_downloads()
    service.check_downloads()
    (job,) = service.store.jobs()
    assert (job["status"], job["code"]) == ("review", "source")


def test_single_file_in_shared_folder(service):
    service.on_webhook(GRAB)
    service.lidarr.queue = set()
    put_download(service, "lidarr/чужое.flac")
    put_download(service, "lidarr/a.flac")
    service.check_downloads()
    service.check_downloads()
    assert service.store.jobs()[0]["source"].endswith("lidarr/a.flac")


def test_failed_and_cancelled_downloads(service, monkeypatch):
    service.on_webhook(GRAB)
    service.lidarr.queue = set()
    service.check_downloads()
    service.check_downloads()
    assert len(service.store.waiting_downloads()) == 1  # клиент мог просто пропасть
    monkeypatch.setattr(service_module, "GONE_AFTER", -1)
    service.check_downloads()
    assert last_event(service) == "cancelled"

    service.on_webhook(GRAB | {"downloadId": "DEF"})
    service.lidarr.failed = True
    service.check_downloads()
    assert last_event(service) == "failed"
    assert service.store.waiting_downloads() == []


def test_several_albums_in_one_download(service):
    service.on_webhook(GRAB | {"albums": [{"id": 5, "mbId": "a"}, {"id": 6, "mbId": "b"}]})
    service.lidarr.queue = set()
    put_download(service, "Сборник/1.flac")
    service.check_downloads()
    service.check_downloads()
    (job,) = service.store.jobs()
    assert job["code"] == "source"
    with pytest.raises(ValueError):
        service.resolve(job["id"])


def test_inbox_waits_until_copied_and_takes_once(service):
    album = service.settings.paths.inbox / "Альбом"
    album.mkdir()
    (album / "1.flac").write_bytes(b"x")
    service.scan_inbox()
    (album / "2.flac").write_bytes(b"x")
    service.scan_inbox()
    assert service.store.jobs() == []
    service.scan_inbox()
    service.scan_inbox()
    assert len(service.store.jobs()) == 1


@pytest.fixture
def job(service, tmp_path):
    source = tmp_path / "Альбом"
    make_tone(source / "1.flac", 1)
    return service.add(source)


@needs_ffmpeg
def test_temporary_failure_is_retried(service, job, monkeypatch):
    def broken(*args, **kwargs):
        raise MetadataUnavailable("нет сети")

    monkeypatch.setattr(service.library, "import_folder", broken)
    result = service.process(job)
    assert (result["status"], result["code"], result["attempts"]) == ("queued", "retry", 1)
    service.run_queue()  # время повтора ещё не пришло
    assert service.store.job(job)["attempts"] == 1
    for _ in service_module.RETRY_DELAYS:
        result = service.process(job)
    assert result["status"] == "failed"


@needs_ffmpeg
def test_review_then_resolve(service, job, monkeypatch):
    seen = []

    def fake_import(folder, choice, **options):
        seen.append(choice)
        return ImportOutcome(False, "no_match", "релиз не найден")

    monkeypatch.setattr(service.library, "import_folder", fake_import)
    result = service.process(job)
    assert (result["status"], result["code"]) == ("review", "no_match")
    service.resolve(job, as_is=True)
    assert seen[-1].as_is

    work = service.settings.paths.work
    assert len(list(work.iterdir())) == 1  # решение не готовит файлы заново
    service.dismiss(job)
    assert list(work.iterdir()) == []
    assert service.store.job(job)["status"] == "dismissed"


@needs_ffmpeg
def test_lidarr_failure_does_not_import_twice(service, job, monkeypatch):
    imports = []

    def fake_import(folder, choice, **options):
        imports.append(options)
        return ImportOutcome(True, album_id=1)

    def broken(*args):
        raise LidarrError("Lidarr недоступен")

    monkeypatch.setattr(service.library, "import_folder", fake_import)
    monkeypatch.setattr(service, "_ordered_releases", lambda *a: ["r"])
    monkeypatch.setattr(service, "_report", broken)
    info = {"artist_path": "/music/Группа", "release_group": "group", "album_id": 5}
    service.store.update_job(job, lidarr=info)
    assert service.process(job)["status"] == "queued"
    assert service.process(job)["status"] == "queued"
    assert imports == [{"artist_dir": "Группа", "release_group": "group", "release_ids": ["r"]}]


def test_artist_folder_must_be_in_library(service):
    assert service.lidarr.artist_dir("/music/Кино") == "Кино"
    assert service.lidarr.artist_dir("/other/Кино") == ""
    assert service.lidarr.artist_dir("/music/a/Кино") == ""
