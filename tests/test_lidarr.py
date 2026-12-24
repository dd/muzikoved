"""Отчёт об импорте в Lidarr. Ответы API подменены."""

from pathlib import Path

import pytest

from muzikoved.lidarr import LidarrClient, LidarrError

INFO = {"download_id": "ABC", "artist_id": 1, "album_id": 5, "quality": {"quality": {"id": 6}}}


@pytest.fixture
def lidarr(settings, monkeypatch):
    settings.paths.library = Path("/library")
    settings.lidarr.url = "http://lidarr"
    settings.lidarr.library_path = "/music"
    client = LidarrClient(settings)
    client.sent = []
    client.accepts = True
    tracks = [
        {"id": n, "foreignTrackId": f"t{n}", "mediumNumber": 1, "absoluteTrackNumber": n}
        for n in (1, 2)
    ]

    def command(name, **body):
        client.sent.append((name, body))

    monkeypatch.setattr(
        client, "album", lambda _: {"releases": [{"id": 7, "foreignReleaseId": "rel"}]}
    )
    monkeypatch.setattr(
        client,
        "tracks",
        lambda _: [t | {"hasFile": client.accepts and bool(client.sent)} for t in tracks],
    )
    monkeypatch.setattr(client, "command", command)
    return client


def item(n, mbid):
    return {"path": Path(f"/library/Кино/А/{n}.flac"), "track_mbid": mbid, "disc": 1, "track": n}


def test_report_maps_paths_and_tracks(lidarr):
    # Второй трек Lidarr знает под другим ID, но на том же месте.
    assert lidarr.report_import(INFO, "rel", [item(1, "t1"), item(2, "другой")])
    ((name, body),) = lidarr.sent
    assert name == "ManualImport"
    assert body["replaceExistingFiles"] is False
    assert [(f["path"], f["trackIds"]) for f in body["files"]] == [
        ("/music/Кино/А/1.flac", [1]),
        ("/music/Кино/А/2.flac", [2]),
    ]
    assert {f["albumReleaseId"] for f in body["files"]} == {7}


def test_unknown_edition_or_track_is_not_reported(lidarr):
    assert not lidarr.report_import(INFO, "нет такого", [item(1, "t1")])
    assert not lidarr.report_import(INFO, "rel", [item(3, "t3")])
    assert lidarr.sent == []


def test_ignored_files_are_an_error(lidarr):
    lidarr.accepts = False
    with pytest.raises(LidarrError):
        lidarr.report_import(INFO, "rel", [item(1, "t1")])
