import json

import pytest

from src.core.local_tracks import load_local_fallback_tracks
from src.queue_manager import QueueManager


@pytest.mark.parametrize("invalid", [
    {"artist": None},
    {"title": 123},
    {"artist": "   "},
    {"title": "   "},
    {"duration_ms": "180000"},
    {"duration_ms": -1},
    {"duration_ms": True},
    {"album": None},
    {"track_number": "1"},
    {"source_name": []},
    {"spotify_id": []},
    {"provider_id": []},
])
def test_malformed_json_track_does_not_poison_queue(tmp_path, invalid):
    path = tmp_path / "tracks.json"
    bad = {"artist": "Artist", "title": "Bad", **invalid}
    path.write_text(json.dumps([bad, {
        "artist": " Artist ", "title": " Good ", "duration_ms": 210000,
    }]), encoding="utf-8")

    tracks = load_local_fallback_tracks(path)
    queue = QueueManager(tracks, tracker=None, shuffle=False, loop=False)

    assert [(track.artist, track.title, track.duration_sec) for track in tracks] == [
        ("Artist", "Good", 210),
    ]
    assert queue.get_next_track().title == "Good"


def test_blank_csv_track_does_not_hide_later_rows(tmp_path):
    path = tmp_path / "tracks.csv"
    path.write_text("title,artist,duration_ms\n   ,Artist,100000\nSong, Artist ,210000\n", encoding="utf-8")

    tracks = load_local_fallback_tracks(path)

    assert [(track.title, track.artist, track.duration_sec) for track in tracks] == [
        ("Song", "Artist", 210),
    ]


@pytest.mark.parametrize("suffix,content", [
    (".json", '[{"title": "Song", "artist": "Artist"}]'),
    (".csv", "title,artist\nSong,Artist\n"),
    (".txt", "Artist - Song\n"),
])
def test_utf8_bom_does_not_change_track_metadata(tmp_path, suffix, content):
    path = tmp_path / ("tracks" + suffix)
    path.write_text(content, encoding="utf-8-sig")

    tracks = load_local_fallback_tracks(path)

    assert [(track.title, track.artist) for track in tracks] == [("Song", "Artist")]
