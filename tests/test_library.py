"""Импорт через настоящий beets. Ответы MusicBrainz подменены, сети нет."""

from pathlib import Path

import mutagen
import pytest
import requests
from beets import metadata_plugins
from beets.autotag import AlbumInfo, TrackInfo
from tests.conftest import make_tone, needs_ffmpeg

from muzikoved.library import (
    ImportChoice,
    MetadataUnavailable,
    MusicLibrary,
    parse_release_id,
)
from muzikoved.store import Store

pytestmark = needs_ffmpeg

TITLES = ["Первая", "Вторая", "Третья"]
RELEASE = "11111111-1111-4111-8111-111111111111"
GROUP = "22222222-2222-4222-8222-222222222222"


def release(release_id=RELEASE, group=GROUP, titles=TITLES, lengths=(1, 1, 1), **extra):
    tracks = [
        TrackInfo(
            title=title,
            track_id=f"rec-{release_id[:4]}-{n}",
            release_track_id=f"track-{release_id[:4]}-{n}",
            artist="Группа",
            index=n,
            medium=1,
            medium_index=n,
            medium_total=len(titles),
            length=length,
        )
        for n, (title, length) in enumerate(zip(titles, lengths, strict=True), 1)
    ]
    values = {"year": 1990, "original_year": 1985, "genres": ["Punk-Rock"], "label": "Лейбл"}
    return AlbumInfo(
        tracks,
        album="Альбом",
        album_id=release_id,
        artist="Группа",
        artist_id="artist",
        releasegroup_id=group,
        mediums=1,
        data_source="MusicBrainz",
        **(values | extra),
    )


@pytest.fixture
def musicbrainz(monkeypatch):
    """Список релизов, которые «знает» MusicBrainz."""
    known = [release()]
    monkeypatch.setattr(metadata_plugins, "candidates", lambda *a, **k: iter(known))
    monkeypatch.setattr(
        metadata_plugins,
        "albums_for_ids",
        lambda ids, *a, **k: iter([r for r in known if r.album_id in ids]),
    )
    return known


@pytest.fixture
def album_dir(tmp_path) -> Path:
    folder = tmp_path / "work" / "album"
    for n, title in enumerate(TITLES, 1):
        path = make_tone(folder / f"{n:02d}.flac", 1)
        tags = mutagen.File(path)
        tags.update({"title": title, "artist": "Группа", "album": "Альбом", "tracknumber": str(n)})
        tags.save()
    return folder


@pytest.fixture
def library(settings, musicbrainz) -> MusicLibrary:
    return MusicLibrary(settings, Store(settings.paths.data / "muzikoved.db"))


def files(library):
    root = library.settings.paths.library
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def test_import_copies_to_library(library, album_dir):
    outcome = library.import_folder(album_dir)
    assert outcome.imported, outcome.reason
    assert files(library) == [
        "Группа/1985 - Альбом/01 - Первая.flac",
        "Группа/1985 - Альбом/02 - Вторая.flac",
        "Группа/1985 - Альбом/03 - Третья.flac",
    ]
    assert len(list(album_dir.iterdir())) == 3
    assert outcome.candidates[0]["release_id"] == RELEASE


def test_lidarr_artist_folder(library, album_dir):
    library.import_folder(album_dir, artist_dir="The Группа")
    assert files(library)[0].startswith("The Группа/1985 - Альбом/")


@pytest.mark.parametrize(
    ("releases", "code"),
    [
        ([], "no_match"),
        ([release(titles=[*TITLES, "Бонус"], lengths=(1, 1, 1, 1))], "track_count"),
        ([release(titles=TITLES[:2], lengths=(1, 1))], "track_count"),
        ([release(lengths=(1, 1, 60))], "length"),
        ([release(titles=["Х", "Y", "Z"])], "weak_match"),
        (
            [release(), release("33333333-3333-4333-8333-333333333333", group="другая")],
            "ambiguous",
        ),
    ],
)
def test_doubts_need_a_person(library, musicbrainz, album_dir, releases, code):
    musicbrainz[:] = releases
    outcome = library.import_folder(album_dir)
    assert (outcome.imported, outcome.code) == (False, code)
    assert files(library) == []


def test_editions_of_one_album_are_not_ambiguous(library, musicbrainz, album_dir):
    musicbrainz.append(release("33333333-3333-4333-8333-333333333333"))
    assert library.import_folder(album_dir).imported


def test_wrong_album_for_order(library, album_dir):
    assert library.import_folder(album_dir, release_group="другая").code == "wrong_album"


def test_person_choice_overrides_doubts(library, musicbrainz, album_dir):
    musicbrainz[:] = [release(titles=[*TITLES, "Бонус"], lengths=(1, 1, 1, 1))]
    assert library.import_folder(album_dir, ImportChoice(release_id=RELEASE)).imported


def test_as_is(library, musicbrainz, album_dir):
    musicbrainz.clear()
    outcome = library.import_folder(album_dir, ImportChoice(as_is=True))
    assert outcome.imported
    assert files(library)[0] == "Группа/Альбом/01 - Первая.flac"
    with pytest.raises(LookupError):
        library.refresh(outcome.album_id)


def test_network_error_is_not_a_missing_release(library, album_dir, monkeypatch):
    def broken(*args, **kwargs):
        raise requests.ConnectionError("нет сети")

    monkeypatch.setattr(metadata_plugins, "candidates", broken)
    with pytest.raises(MetadataUnavailable):
        library.import_folder(album_dir)


def test_duplicate_is_replaced_only_on_request(library, album_dir):
    first = library.import_folder(album_dir)
    album = library.album(first.album_id)
    library.layers.override(album.items()[0], "title", "Моё название")

    assert library.import_folder(album_dir).code == "duplicate"

    second = library.import_folder(album_dir, ImportChoice(duplicate="replace"))
    assert second.imported
    assert len(library.lib.albums()) == 1
    # Правка перешла к новым файлам, а старые сохранены.
    assert library.album(second.album_id).items()[0].title == "Моё название"
    kept = library.settings.paths.quarantine / "replaced"
    assert len(list(kept.rglob("*.flac"))) == 3


def test_layers_survive_refresh(library, musicbrainz, album_dir, monkeypatch):
    album_id = library.import_folder(album_dir).album_id
    library.layers.store.set_genre_rule("punkrock", "Punk")
    album = library.album(album_id)
    library.layers.override(album, "label", "Мой лейбл")

    assert {c["field"] for c in library.plan_all()} == {"genres", "label"}
    assert library.apply_all() == 3
    assert library.apply_all() == 0

    updated = release(titles=["Первая (новая)", *TITLES[1:]], label="Другой")
    monkeypatch.setattr(metadata_plugins, "album_for_id", lambda *a, **k: updated)
    library.refresh(album_id)
    album = library.album(album_id)
    tags = mutagen.File(album.items()[0].filepath)
    assert tags["title"] == ["Первая (новая)"]
    assert tags["genre"] == ["Punk"]
    assert tags["label"] == ["Мой лейбл"]

    library.layers.override(album, "label", None)
    library.layers.apply(album)
    assert library.album(album_id).label == "Другой"


def test_failed_refresh_keeps_overrides(library, album_dir, monkeypatch):
    album_id = library.import_folder(album_dir).album_id
    album = library.album(album_id)
    library.layers.override(album, "label", "Мой лейбл")
    library.layers.apply(album)

    def broken(*args, **kwargs):
        raise requests.ConnectionError("нет сети")

    monkeypatch.setattr(metadata_plugins, "album_for_id", broken)
    with pytest.raises(MetadataUnavailable):
        library.refresh(album_id)
    assert library.album(album_id).label == "Мой лейбл"


def test_override_rejects_unknown_field(library, album_dir):
    album = library.album(library.import_folder(album_dir).album_id)
    with pytest.raises(ValueError, match="нельзя править"):
        library.layers.override(album, "path", "/etc")


def test_folder_names_beets_would_change(library):
    assert library.is_valid_folder("Кино")
    assert not library.is_valid_folder("R.E.M.")


def test_parse_release_id():
    assert parse_release_id(f"https://musicbrainz.org/release/{RELEASE}?x=1") == RELEASE
    assert parse_release_id(f" {RELEASE} ") == RELEASE
    for bad in ("Кино", f"https://musicbrainz.org/release-group/{RELEASE}"):
        with pytest.raises(ValueError):
            parse_release_id(bad)
