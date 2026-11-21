import json
import time

import pytest
import requests

from src.core.source_errors import SourceError
from src.models import Track
from src.sources.exceptions import SourceAuthError, SourceTemporaryError
from src.sources.spotify_adapter import SpotifyAdapter
from src.spotify_client import SpotifyClient, SpotifyEmbedParser, SpotifyIngestionError

PLAYLIST_ID = "37i9dQZF1DXcBWIGoYBM5M"
SOURCE = f"https://open.spotify.com/playlist/{PLAYLIST_ID}"


def playlist_entity(count):
    return {
        "name": "Playlist",
        "type": "playlist",
        "trackList": [
            {"title": f"Song {index}", "artists": [{"name": "Artist"}], "uri": f"spotify:track:{index:022d}"}
            for index in range(count)
        ],
    }


def embed_response(count, token="anonymous-token"):
    state = {"data": {"entity": playlist_entity(count)}}
    if token is not None:
        state["settings"] = {"session": {"accessToken": token}}
    payload = {"props": {"pageProps": {"state": state}}}
    return response(payload)


def metadata_response(payload=None, status=200, headers=None):
    body = {"length": 0} if payload is None else payload
    return response(body, status=status, headers=headers)


def response(payload, status=200, headers=None):
    result = requests.Response()
    result.status_code = status
    result.encoding = "utf-8"
    result._content = json.dumps(payload).encode("utf-8")
    if headers:
        result.headers.update(headers)
    return result


def install_get(monkeypatch, *responses):
    calls = []

    def get(url, **kwargs):
        calls.append((url, kwargs))
        return responses[len(calls) - 1]

    monkeypatch.setattr("src.spotify_client.requests.get", get)
    return calls


@pytest.mark.parametrize("count", [0, 100, 150])
def test_parser_accepts_any_playlist_entry_count(count):
    tracks = SpotifyEmbedParser.parse(json.dumps(playlist_entity(count)), entity_type="playlist")

    assert [track.title for track in tracks] == [f"Song {index}" for index in range(count)]


@pytest.mark.parametrize("count", [0, 1, 100, 150])
def test_complete_playlist_is_accepted(monkeypatch, count):
    calls = install_get(monkeypatch, embed_response(count), metadata_response({"length": count}))

    tracks = SpotifyClient().fetch_embed_tracks("playlist", PLAYLIST_ID)

    assert len(tracks) == count
    assert calls[0][0] == f"https://open.spotify.com/embed/playlist/{PLAYLIST_ID}"
    assert calls[1][0] == f"https://spclient.wg.spotify.com/playlist/v2/playlist/{PLAYLIST_ID}?format=json"
    assert calls[1][1]["headers"]["Authorization"] == "Bearer anonymous-token"


@pytest.mark.parametrize("embed_count,reported", [(100, 150), (150, 100), (0, 1)])
def test_mismatched_playlist_counts_are_rejected(monkeypatch, embed_count, reported):
    install_get(monkeypatch, embed_response(embed_count), metadata_response({"length": reported}))

    with pytest.raises(SourceError) as ctx:
        SpotifyClient().fetch_embed_tracks("playlist", PLAYLIST_ID)

    message = str(ctx.value)
    assert str(embed_count) in message
    assert str(reported) in message


def test_count_mismatch_is_permanent_through_adapter(monkeypatch):
    install_get(monkeypatch, embed_response(100), metadata_response({"length": 150}))

    with pytest.raises(SourceError) as ctx:
        SpotifyAdapter(client=SpotifyClient()).fetch_sources([SOURCE])

    assert not isinstance(ctx.value, SourceTemporaryError)
    assert "150" in str(ctx.value)
    assert "100" in str(ctx.value)

def test_missing_playlist_token_fails_before_metadata_request(monkeypatch):
    calls = install_get(monkeypatch, embed_response(3, token=None))

    with pytest.raises(SpotifyIngestionError, match="token"):
        SpotifyClient().fetch_embed_tracks("playlist", PLAYLIST_ID)

    assert len(calls) == 1


@pytest.mark.parametrize("payload", [{}, {"length": True}, {"length": -1}, {"length": "3"}, {"length": 3.0}, {"length": None}])
def test_invalid_metadata_length_is_temporary(monkeypatch, payload):
    install_get(monkeypatch, embed_response(3), metadata_response(payload))

    with pytest.raises(SpotifyIngestionError):
        SpotifyClient().fetch_embed_tracks("playlist", PLAYLIST_ID)


def test_unparseable_metadata_is_temporary(monkeypatch):
    broken = requests.Response()
    broken.status_code = 200
    broken._content = b"not json"
    install_get(monkeypatch, embed_response(3), broken)

    with pytest.raises(SpotifyIngestionError):
        SpotifyClient().fetch_embed_tracks("playlist", PLAYLIST_ID)


@pytest.mark.parametrize("status,expected", [(403, SourceAuthError), (429, SourceTemporaryError), (503, SourceTemporaryError)])
def test_metadata_http_failure_keeps_adapter_classification(monkeypatch, status, expected):
    headers = {"Retry-After": "45"} if status == 429 else None
    install_get(monkeypatch, embed_response(3), metadata_response({"length": 3}, status=status, headers=headers))

    with pytest.raises(expected) as ctx:
        SpotifyAdapter(client=SpotifyClient()).fetch_sources([SOURCE])

    assert ctx.value.status_code == status
    if status == 429:
        assert ctx.value.retry_after == 45


def test_count_mismatch_never_falls_back_to_stale_verified_cache(tmp_path, monkeypatch):
    client = SpotifyClient(cache_path=tmp_path / "tracks.json", ttl_hours=1)
    client.save_cache([Track(title="Old", artist="Artist")], [SOURCE])
    data = json.loads(client.cache_path.read_text(encoding="utf-8"))
    data["saved_at"] = int(time.time()) - 7200
    client.cache_path.write_text(json.dumps(data), encoding="utf-8")
    install_get(monkeypatch, embed_response(100), metadata_response({"length": 150}))

    with pytest.raises(SourceError) as ctx:
        client.fetch_sources([SOURCE])

    assert "150" in str(ctx.value)
    assert "100" in str(ctx.value)


def test_verified_cache_hit_avoids_http(tmp_path, monkeypatch):
    client = SpotifyClient(cache_path=tmp_path / "tracks.json")
    tracks = [Track(title=f"Song {index}", artist="Artist") for index in range(150)]
    client.save_cache(tracks, [SOURCE])
    monkeypatch.setattr("src.spotify_client.requests.get", lambda *args, **kwargs: pytest.fail("network used"))

    loaded = client.fetch_sources([SOURCE])

    assert [track.title for track in loaded] == [track.title for track in tracks]


@pytest.mark.parametrize("with_breakdown", [True, False])
def test_unversioned_batch_cache_is_rejected_even_for_stale_fallback(tmp_path, with_breakdown):
    source = "spotify:playlist:" + "A" * 22
    client = SpotifyClient(cache_path=tmp_path / "tracks.json")
    client.save_cache([Track(title="Old", artist="Artist")], [source])
    data = json.loads(client.cache_path.read_text(encoding="utf-8"))
    data.pop("cache_schema_version")
    if not with_breakdown:
        data.pop("source_tracks")
    client.cache_path.write_text(json.dumps(data), encoding="utf-8")

    assert client.load_cache(sources=[source]) == []
    assert client.load_cache(sources=[source], max_age_seconds=float("inf")) == []


def test_unversioned_superset_does_not_block_cache_replacement(tmp_path):
    client = SpotifyClient(cache_path=tmp_path / "tracks.json")
    batch = ["https://open.spotify.com/playlist/A", "https://open.spotify.com/playlist/B"]
    client.save_cache([Track(title="Old", artist="Artist")], batch)
    data = json.loads(client.cache_path.read_text(encoding="utf-8"))
    data.pop("cache_schema_version")
    client.cache_path.write_text(json.dumps(data), encoding="utf-8")

    client.save_cache([Track(title="New", artist="Artist")], [batch[0]])

    data = json.loads(client.cache_path.read_text(encoding="utf-8"))
    assert data["sources"] == [batch[0]]
    assert [track["title"] for track in data["tracks"]] == ["New"]


def test_verified_cache_reuses_arbitrary_counts_and_source_order(tmp_path, monkeypatch):
    client = SpotifyClient(cache_path=tmp_path / "tracks.json")
    source_a = "https://open.spotify.com/playlist/A"
    source_b = "https://open.spotify.com/playlist/B"
    tracks_a = [Track(title=f"A {index}", artist="Artist", source_name="A") for index in range(105)]
    tracks_b = [Track(title=f"B {index}", artist="Artist", source_name="B") for index in range(120)]
    client.save_cache(
        tracks_a + tracks_b,
        [source_a, source_b],
        source_tracks={source_a.lower(): tracks_a, source_b.lower(): tracks_b},
    )
    monkeypatch.setattr("src.spotify_client.requests.get", lambda *args, **kwargs: pytest.fail("network used"))

    loaded = client.fetch_sources([source_b, source_a])

    assert [track.title for track in loaded] == [track.title for track in tracks_b] + [track.title for track in tracks_a]