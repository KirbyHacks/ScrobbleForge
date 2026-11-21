import random
import sqlite3
import sys
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch
from xml.dom import minidom

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tests.unit._dependency_guard import ensure_dependencies_mocked

ensure_dependencies_mocked()

import pylast
import requests
from src.models import Track
from src.quota_tracker import QuotaTracker
from src.queue_manager import QueueManager
from src.engine import ScrobblerEngine, is_transient_error
from src.lastfm_client import LastFMClient, LastFMTemporaryError, LastFMRateLimitError, LastFMAuthError
from src.spotify_client import SpotifyIngestionError
from src.config import AppConfig, LastFMConfig, SpotifyConfig, EngineConfig, SystemConfig


class MockLastFM:
    def __init__(self):
        self.scrobbles = []
        self.now_playing = []

    def update_now_playing(self, track):
        self.now_playing.append(track)
        return True

    def scrobble(self, track, timestamp=None):
        self.scrobbles.append((track, timestamp))
        return True


class TestScrobblerEngine(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_state.db"
        self.tracker = QuotaTracker(self.db_path)
        self.mock_lfm = MockLastFM()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_due_refresh_waits_for_pending_retry_without_duplicate_delivery(self):
        for shuffle in (False, True):
            with self.subTest(shuffle=shuffle), patch("src.queue_manager.random.shuffle"):
                tracker = QuotaTracker(Path(self.temp_dir.name) / f"retry_{shuffle}.db")
                tracks = [Track(title=t, artist="Artist") for t in ("A", "B")]
                queue = QueueManager(tracks, tracker, shuffle=shuffle, loop=False)
                config = AppConfig(
                    lastfm=LastFMConfig(api_key="k", api_secret="s"),
                    spotify=SpotifyConfig(sources=["spotify:playlist:test"]),
                    engine=EngineConfig(mode="realistic", shuffle=shuffle, loop=False),
                )
                stop = threading.Event()
                service = MagicMock()
                service.fetch_sources.return_value = tracks
                engine = ScrobblerEngine(
                    config, self.mock_lfm, queue=queue, tracker=tracker,
                    stop_event=stop, source_service=service,
                )
                attempts, delivered = [], []

                def execute(track):
                    attempts.append(track.title)
                    if len(attempts) == 1:
                        engine.last_refresh_time = 0
                        raise LastFMTemporaryError("temporary outage")
                    delivered.append(track.title)
                    if len(attempts) >= 4:
                        stop.set()
                    return True

                with patch.object(stop, "wait", return_value=False), patch.object(
                    engine, "_execute_realistic_step", side_effect=execute
                ):
                    engine.run()
                self.assertEqual(attempts, ["A", "A", "B"])
                self.assertEqual(delivered, ["A", "B"])
                self.assertEqual(tracker.get_state("queue_index"), "2")
                service.fetch_sources.assert_called_once()

    def test_quota_is_rechecked_after_each_wait(self):
        config = AppConfig(lastfm=LastFMConfig(api_key="k", api_secret="s"), spotify=SpotifyConfig())
        tracker = MagicMock()
        tracker.get_state.return_value = None
        tracker.can_scrobble.side_effect = [(False, 10), (False, 1), (True, 0)]
        stop = threading.Event()
        engine = ScrobblerEngine(config, self.mock_lfm, tracker=tracker, stop_event=stop)
        with patch.object(stop, "wait", return_value=False) as wait:
            engine._check_and_enforce_daily_quota()
        self.assertEqual([call.kwargs["timeout"] for call in wait.call_args_list], [10, 1])
        self.assertEqual(tracker.can_scrobble.call_count, 3)

    def test_shutdown_interrupts_quota_wait_without_submitting(self):
        config = AppConfig(lastfm=LastFMConfig(api_key="k", api_secret="s"), spotify=SpotifyConfig())
        queue = QueueManager([Track(title="A", artist="Artist")], self.tracker, shuffle=False, loop=False)
        stop = threading.Event()
        engine = ScrobblerEngine(config, self.mock_lfm, queue=queue, tracker=self.tracker, stop_event=stop)

        def shutdown(timeout=None):
            stop.set()
            return True

        with patch.object(self.tracker, "can_scrobble", return_value=(False, 10)), patch.object(
            stop, "wait", side_effect=shutdown
        ):
            engine.run()
        self.assertEqual(self.mock_lfm.scrobbles, [])
        self.assertEqual(queue.current_index, 0)

    def test_transient_scrobble_response_error_keeps_track_uncommitted(self):
        """a malformed or ambiguous last.fm response must not commit queue progress."""
        cfg = AppConfig(
            lastfm=LastFMConfig(api_key="k", api_secret="s", username="u"),
            spotify=SpotifyConfig(),
            engine=EngineConfig(mode="custom_interval", max_daily_scrobbles=2750, custom_interval_seconds=0),
            system=SystemConfig(data_dir=Path(self.temp_dir.name)),
        )
        track = Track(title="Retry me", artist="Artist", duration_ms=180000)
        queue = QueueManager(tracks=[track], tracker=self.tracker, shuffle=False, loop=False)
        self.tracker.set_state("queue_index", "0")
        lastfm = MagicMock()
        lastfm.scrobble.side_effect = LastFMTemporaryError("malformed response")
        stop_event = threading.Event()

        def stop_on_backoff(*args, **kwargs):
            stop_event.set()
            return True

        with patch.object(stop_event, "wait", side_effect=stop_on_backoff):
            engine = ScrobblerEngine(
                config=cfg, lastfm=lastfm, spotify=None, queue=queue,
                tracker=self.tracker, stop_event=stop_event,
            )
            engine.run()

        self.assertIs(engine.pending_track, track)
        self.assertEqual(self.tracker.get_state("queue_index"), "0")
        self.assertEqual(queue.current_index, 1)  # in-memory pointer advanced, but not persisted

    def test_max_limit_timeline_advancement(self):
        cfg = AppConfig(
            lastfm=LastFMConfig(api_key="k", api_secret="s", username="u"),
            spotify=SpotifyConfig(),
            engine=EngineConfig(mode="max_limit", max_daily_scrobbles=2750),
            system=SystemConfig(data_dir=Path(self.temp_dir.name)),
        )

        tracks = [
            Track(title="Song 1", artist="Artist 1", duration_ms=180000),
            Track(title="Song 2", artist="Artist 2", duration_ms=200000),
        ]
        qm = QueueManager(tracks=tracks, tracker=self.tracker, shuffle=False, loop=False)
        stop_event = threading.Event()

        with patch.object(stop_event, "wait", return_value=False):
            engine = ScrobblerEngine(
                config=cfg,
                lastfm=self.mock_lfm,
                spotify=None,
                queue=qm,
                tracker=self.tracker,
                stop_event=stop_event,
            )

            initial_cursor = engine.virtual_timeline_cursor
            self.assertIsNotNone(initial_cursor)

            track1 = qm.get_next_track()
            engine._execute_max_limit_step(track1)
            ts1 = initial_cursor
            ts2 = engine.virtual_timeline_cursor

            self.assertEqual(ts2, ts1 + 180 + 2)
            self.assertGreater(ts2, ts1 + track1.duration_sec)

    def test_max_limit_timeline_never_moves_backwards_when_catching_up_to_present(self):
        """virtual timeline never jumps backwards when catching up to now."""
        cfg = AppConfig(
            lastfm=LastFMConfig(api_key="k", api_secret="s", username="u"),
            spotify=SpotifyConfig(),
            engine=EngineConfig(mode="max_limit", max_daily_scrobbles=2750),
            system=SystemConfig(data_dir=Path(self.temp_dir.name)),
        )
        tracks = [
            Track(title="Song A", artist="Artist A", duration_ms=180000),
            Track(title="Song B", artist="Artist B", duration_ms=200000),
            Track(title="Song C", artist="Artist C", duration_ms=210000),
        ]
        qm = QueueManager(tracks=tracks, tracker=self.tracker, shuffle=False, loop=False)
        stop_event = threading.Event()

        engine = ScrobblerEngine(
            config=cfg,
            lastfm=self.mock_lfm,
            spotify=None,
            queue=qm,
            tracker=self.tracker,
            stop_event=stop_event,
        )

        now = int(time.time())
        # set cursor right at now - 30s
        engine.virtual_timeline_cursor = now - 30
        self.mock_lfm.scrobbles.clear()

        sim_now = [now]
        def advance_wait(timeout=None):
            if timeout:
                sim_now[0] += int(timeout)
            return False

        with patch("time.time", side_effect=lambda: sim_now[0]), patch.object(stop_event, "wait", side_effect=advance_wait):
            for t in tracks:
                engine._execute_max_limit_step(t)

        submitted_timestamps = [ts for (_, ts) in self.mock_lfm.scrobbles]
        durations = [t.duration_sec for t in tracks]

        self.assertEqual(len(submitted_timestamps), 3)
        for i in range(len(submitted_timestamps) - 1):
            ts_n = submitted_timestamps[i]
            ts_next = submitted_timestamps[i + 1]
            prev_dur = durations[i]
            self.assertGreater(
                ts_next,
                ts_n + prev_dur,
                f"Timeline jumped backwards or overlapped: ts[{i+1}]={ts_next} <= ts[{i}]={ts_n} + {prev_dur}",
            )

    def test_max_limit_monotonicity_property_over_consecutive_tracks(self):
        """twenty consecutive tracks produce strictly monotonic timestamps."""
        cfg = AppConfig(
            lastfm=LastFMConfig(api_key="k", api_secret="s", username="u"),
            spotify=SpotifyConfig(),
            engine=EngineConfig(mode="max_limit", max_daily_scrobbles=2750),
            system=SystemConfig(data_dir=Path(self.temp_dir.name)),
        )
        tracks = [
            Track(
                title=f"Track {i}",
                artist="Artist",
                duration_ms=random.randint(25000, 300000),
            )
            for i in range(20)
        ]
        qm = QueueManager(tracks=tracks, tracker=self.tracker, shuffle=False, loop=False)
        stop_event = threading.Event()

        engine = ScrobblerEngine(
            config=cfg,
            lastfm=self.mock_lfm,
            spotify=None,
            queue=qm,
            tracker=self.tracker,
            stop_event=stop_event,
        )

        self.mock_lfm.scrobbles.clear()
        with patch.object(stop_event, "wait", return_value=False):
            for t in tracks:
                engine._execute_max_limit_step(t)

        submitted_timestamps = [ts for (_, ts) in self.mock_lfm.scrobbles]
        self.assertEqual(len(submitted_timestamps), 20)
        for i in range(len(submitted_timestamps) - 1):
            delta = submitted_timestamps[i + 1] - submitted_timestamps[i]
            self.assertGreater(
                delta,
                0,
                f"Negative or zero delta at index {i}: {submitted_timestamps[i+1]} - {submitted_timestamps[i]} = {delta}",
            )
            expected_min_delta = max(30, tracks[i].duration_sec) + 2
            self.assertGreaterEqual(delta, expected_min_delta)

    def test_max_limit_restart_preserves_forward_continuity(self):
        """engine restart resumes virtual timeline cursor without resetting to past."""
        cfg = AppConfig(
            lastfm=LastFMConfig(api_key="k", api_secret="s", username="u"),
            spotify=SpotifyConfig(),
            engine=EngineConfig(mode="max_limit", max_daily_scrobbles=2750),
            system=SystemConfig(data_dir=Path(self.temp_dir.name)),
        )
        track1 = Track(title="Song 1", artist="Artist", duration_ms=180000)
        track2 = Track(title="Song 2", artist="Artist", duration_ms=200000)
        qm1 = QueueManager(tracks=[track1], tracker=self.tracker, shuffle=False, loop=False)
        stop_event = threading.Event()

        with patch.object(stop_event, "wait", return_value=False):
            engine1 = ScrobblerEngine(
                config=cfg,
                lastfm=self.mock_lfm,
                spotify=None,
                queue=qm1,
                tracker=self.tracker,
                stop_event=stop_event,
            )
            self.mock_lfm.scrobbles.clear()
            engine1._execute_max_limit_step(track1)
            emitted_ts1 = self.mock_lfm.scrobbles[-1][1]
            saved_cursor = engine1.virtual_timeline_cursor

            # simulate engine restart with same persistent tracker
            qm2 = QueueManager(tracks=[track2], tracker=self.tracker, shuffle=False, loop=False)
            engine2 = ScrobblerEngine(
                config=cfg,
                lastfm=self.mock_lfm,
                spotify=None,
                queue=qm2,
                tracker=self.tracker,
                stop_event=stop_event,
            )
            self.assertEqual(engine2.virtual_timeline_cursor, saved_cursor)
            engine2._execute_max_limit_step(track2)
            emitted_ts2 = self.mock_lfm.scrobbles[-1][1]
            self.assertEqual(emitted_ts2, saved_cursor)
            self.assertGreater(emitted_ts2, emitted_ts1 + track1.duration_sec)

    def test_max_limit_timeline_advancement_enforces_30s_minimum_for_short_tracks(self):
        """short tracks advance virtual timeline by at least 30s plus padding."""
        cfg = AppConfig(
            lastfm=LastFMConfig(api_key="k", api_secret="s", username="u"),
            spotify=SpotifyConfig(),
            engine=EngineConfig(mode="max_limit", max_daily_scrobbles=2750),
            system=SystemConfig(data_dir=Path(self.temp_dir.name)),
        )
        short_track = Track(title="Interlude", artist="Artist", duration_ms=12000)
        qm = QueueManager(tracks=[short_track], tracker=self.tracker, shuffle=False, loop=False)
        stop_event = threading.Event()

        with patch.object(stop_event, "wait", return_value=False):
            engine = ScrobblerEngine(
                config=cfg,
                lastfm=self.mock_lfm,
                spotify=None,
                queue=qm,
                tracker=self.tracker,
                stop_event=stop_event,
            )

            initial_cursor = engine.virtual_timeline_cursor
            engine._execute_max_limit_step(short_track)

            # timeline must advance by 30s minimum plus 2s padding
            expected_cursor = initial_cursor + 30 + 2
            self.assertEqual(engine.virtual_timeline_cursor, expected_cursor)

    @patch("pylast._Request")
    def test_lastfm_client_scrobble_and_now_playing_enforces_30s_clamp(self, mock_request_cls):
        """last.fm client passes at least 30s for short tracks."""
        mock_req_inst = MagicMock()
        mock_req_inst.execute.return_value = minidom.parseString(
            '<scrobbles accepted="1" ignored="0"><scrobble><ignoredMessage code="0"/></scrobble></scrobbles>'
        )
        mock_request_cls.return_value = mock_req_inst

        client = LastFMClient.__new__(LastFMClient)
        client.network = MagicMock()

        # short track under 30s
        short_track = Track(title="Intro", artist="Artist", duration_ms=10000)
        self.assertEqual(short_track.duration_sec, 10)

        client.scrobble(short_track, timestamp=1700000000)
        self.assertTrue(mock_request_cls.called)
        call_params = mock_request_cls.call_args[0][2]
        self.assertEqual(call_params["duration[0]"], "30")  # clamped to last.fm 30s minimum
        self.assertEqual(call_params["artist[0]"], "Artist")
        self.assertEqual(call_params["track[0]"], "Intro")
        self.assertEqual(call_params["timestamp[0]"], "1700000000")

        client.update_now_playing(short_track)
        client.network.update_now_playing.assert_called_with(
            artist="Artist",
            title="Intro",
            album=None,
            album_artist=None,
            track_number=1,
            duration=30,  # clamped to last.fm 30s minimum
        )

        # normal track over 30s
        normal_track = Track(title="Full Song", artist="Artist", duration_ms=200000)
        self.assertEqual(normal_track.duration_sec, 200)

        client.scrobble(normal_track, timestamp=1700000100)
        call_params2 = mock_request_cls.call_args[0][2]
        self.assertEqual(call_params2["duration[0]"], "200")  # authentic duration
        self.assertEqual(call_params2["artist[0]"], "Artist")
        self.assertEqual(call_params2["track[0]"], "Full Song")
        self.assertEqual(call_params2["timestamp[0]"], "1700000100")

        client.update_now_playing(normal_track)
        client.network.update_now_playing.assert_called_with(
            artist="Artist",
            title="Full Song",
            album=None,
            album_artist=None,
            track_number=1,
            duration=200,  # authentic duration
        )

    @patch("threading.Event.wait", return_value=False)
    def test_transient_error_triggers_retry_and_resets_on_success(self, mock_wait):
        """transient errors increment error count and retry without skipping track."""
        cfg = AppConfig(
            lastfm=LastFMConfig(api_key="k", api_secret="s", username="u"),
            spotify=SpotifyConfig(),
            engine=EngineConfig(mode="custom_interval", custom_interval_seconds=0),
            system=SystemConfig(data_dir=Path(self.temp_dir.name)),
        )
        track = Track(title="Retry Song", artist="Retry Artist", duration_ms=180000)
        qm = QueueManager(tracks=[track], tracker=self.tracker, shuffle=False, loop=False)
        stop_event = threading.Event()

        mock_lfm = MagicMock()
        # fail once with transient error then succeed
        mock_lfm.scrobble.side_effect = [LastFMTemporaryError("Temporary 503"), True]

        engine = ScrobblerEngine(
            config=cfg,
            lastfm=mock_lfm,
            spotify=None,
            queue=qm,
            tracker=self.tracker,
            stop_event=stop_event,
        )

        engine.run()

        self.assertEqual(mock_lfm.scrobble.call_count, 2)
        self.assertEqual(engine.consecutive_errors, 0)
        self.assertFalse(engine.circuit_broken)
        self.assertIsNone(engine.pending_track)

    def test_deterministic_bugs_halt_immediately(self):
        """logic errors raise immediately and stop the engine."""
        cfg = AppConfig(
            lastfm=LastFMConfig(api_key="k", api_secret="s", username="u"),
            spotify=SpotifyConfig(),
            engine=EngineConfig(mode="custom_interval", custom_interval_seconds=0),
            system=SystemConfig(data_dir=Path(self.temp_dir.name)),
        )
        stop_event = threading.Event()

        track_key = Track(title="Bug Song", artist="Bug Artist", duration_ms=180000)
        qm_key = QueueManager(tracks=[track_key], tracker=None, shuffle=False, loop=False)
        mock_lfm_key = MagicMock()
        mock_lfm_key.scrobble.side_effect = KeyError("missing_key_in_logic")
        engine_key = ScrobblerEngine(
            config=cfg,
            lastfm=mock_lfm_key,
            spotify=None,
            queue=qm_key,
            tracker=self.tracker,
            stop_event=stop_event,
        )
        with self.assertRaises(KeyError):
            engine_key.run()

        track_attr = Track(title="Bug Song 2", artist="Bug Artist 2", duration_ms=180000)
        qm_attr = QueueManager(tracks=[track_attr], tracker=None, shuffle=False, loop=False)
        mock_lfm_attr = MagicMock()
        mock_lfm_attr.scrobble.side_effect = AttributeError("NoneType has no attribute 'name'")
        engine_attr = ScrobblerEngine(
            config=cfg,
            lastfm=mock_lfm_attr,
            spotify=None,
            queue=qm_attr,
            tracker=self.tracker,
            stop_event=stop_event,
        )
        with self.assertRaises(AttributeError):
            engine_attr.run()

    @patch("threading.Event.wait", return_value=False)
    def test_circuit_breaker_trips_after_threshold_consecutive_failures(self, mock_wait):
        """circuit breaker trips after threshold consecutive failures."""
        cfg = AppConfig(
            lastfm=LastFMConfig(api_key="k", api_secret="s", username="u"),
            spotify=SpotifyConfig(),
            engine=EngineConfig(mode="custom_interval", custom_interval_seconds=0),
            system=SystemConfig(data_dir=Path(self.temp_dir.name)),
        )
        track = Track(title="CB Song", artist="CB Artist", duration_ms=180000)
        qm = QueueManager(tracks=[track], tracker=self.tracker, shuffle=False, loop=True)
        stop_event = threading.Event()

        mock_lfm = MagicMock()
        mock_lfm.scrobble.side_effect = LastFMTemporaryError("Service Unavailable 503")

        engine = ScrobblerEngine(
            config=cfg,
            lastfm=mock_lfm,
            spotify=None,
            queue=qm,
            tracker=self.tracker,
            stop_event=stop_event,
            circuit_breaker_threshold=5,
        )

        engine.run()

        self.assertTrue(engine.circuit_broken)
        self.assertEqual(engine.consecutive_errors, 5)
        self.assertEqual(mock_lfm.scrobble.call_count, 5)

    def test_transient_error_classification(self):
        """transient error helper classifies network and service errors versus logic bugs."""
        self.assertTrue(is_transient_error(LastFMTemporaryError("503")))
        self.assertTrue(is_transient_error(LastFMRateLimitError("rate limited")))
        self.assertTrue(is_transient_error(requests.RequestException("connection drop")))
        self.assertTrue(is_transient_error(sqlite3.OperationalError("database is locked")))
        self.assertTrue(is_transient_error(SpotifyIngestionError("network issue")))
        self.assertTrue(is_transient_error(ConnectionError("socket dropped")))
        self.assertTrue(is_transient_error(TimeoutError("timed out")))
        self.assertTrue(is_transient_error(pylast.WSError(None, 503, "Connection to the API failed with HTTP code 503")))

        # deterministic bugs are not transient
        self.assertFalse(is_transient_error(KeyError("missing_field")))
        self.assertFalse(is_transient_error(AttributeError("no attribute")))
        self.assertFalse(is_transient_error(TypeError("bad type")))
        self.assertFalse(is_transient_error(ZeroDivisionError("zero division")))
        self.assertFalse(is_transient_error(ValueError("bad value")))

    def test_max_limit_simulation_2000_steps_monotonic_and_non_future(self):
        """synthetic simulation ensuring emitted timestamps never exceed wall clock."""
        mock_tracker = MagicMock(spec=QuotaTracker)
        mock_tracker.get_state.return_value = None
        mock_tracker.get_rolling_24h_count.return_value = 1
        cfg = AppConfig(
            lastfm=LastFMConfig(api_key="k", api_secret="s", username="u"),
            spotify=SpotifyConfig(),
            engine=EngineConfig(mode="max_limit", max_daily_scrobbles=2750),
            system=SystemConfig(data_dir=Path(self.temp_dir.name)),
        )
        tracks = [
            Track(title=f"Synthetic Track {i}", artist="Artist", duration_ms=random.randint(30000, 240000))
            for i in range(50)
        ]
        qm = QueueManager(tracks=tracks, tracker=mock_tracker, shuffle=False, loop=True)
        stop_event = threading.Event()

        mock_lfm = MockLastFM()
        engine = ScrobblerEngine(
            config=cfg,
            lastfm=mock_lfm,
            spotify=None,
            queue=qm,
            tracker=mock_tracker,
            stop_event=stop_event,
        )

        simulated_now = [1700000000]
        # start timeline three days ago
        engine.virtual_timeline_cursor = simulated_now[0] - (3 * 86400)

        with patch("time.time", side_effect=lambda: simulated_now[0]), patch.object(stop_event, "wait", return_value=False):
            for step in range(2000):
                simulated_now[0] += 32
                t = qm.get_next_track()
                engine._execute_max_limit_step(t)
                last_scrobble = mock_lfm.scrobbles[-1]
                effective_ts = last_scrobble[1]
                self.assertLessEqual(
                    effective_ts,
                    simulated_now[0],
                    f"Timestamp breached future at step {step}: ts={effective_ts} > now={simulated_now[0]}",
                )

        self.assertEqual(len(mock_lfm.scrobbles), 2000)

    @patch("pylast._Request.execute")
    def test_lastfm_client_scrobble_detects_ignored_message(self, mock_execute):
        """last.fm client returns false when response contains ignored message."""
        client = LastFMClient.__new__(LastFMClient)
        client.network = MagicMock()
        client.network._get_ws_auth.return_value = ("api_key", "api_secret", "session_key")
        client.network.is_caching_enabled.return_value = False
        track = Track(title="Ignored Track", artist="Artist", duration_ms=180000)

        # last.fm response with ignored code
        xml_ignored = minidom.parseString(
            '<scrobbles accepted="0" ignored="1"><scrobble>'
            '<track>Ignored Track</track><artist>Artist</artist>'
            '<ignoredMessage code="3">Timestamp too new</ignoredMessage>'
            '</scrobble></scrobbles>'
        )
        mock_execute.return_value = xml_ignored
        success = client.scrobble(track, timestamp=1700000000)
        self.assertFalse(success)

        # last.fm response with accepted code
        xml_ok = minidom.parseString(
            '<scrobbles accepted="1" ignored="0"><scrobble>'
            '<track>Ignored Track</track><artist>Artist</artist>'
            '<ignoredMessage code="0"/>'
            '</scrobble></scrobbles>'
        )
        mock_execute.return_value = xml_ok
        success_ok = client.scrobble(track, timestamp=1700000000)
        self.assertTrue(success_ok)

    @patch("pylast._Request.execute")
    def test_lastfm_client_scrobble_none_doc_raises_temporary_error(self, mock_execute):
        """last.fm client raises temporary error when xml document is none."""
        client = LastFMClient.__new__(LastFMClient)
        client.network = MagicMock()
        client.network._get_ws_auth.return_value = ("api_key", "api_secret", "session_key")
        client.network.is_caching_enabled.return_value = False
        track = Track(title="Test Track", artist="Artist", duration_ms=180000)

        mock_execute.return_value = None
        with self.assertRaises(LastFMTemporaryError):
            client.scrobble(track, timestamp=1700000000)

    @patch("pylast._Request.execute")
    def test_lastfm_client_scrobble_missing_scrobbles_tag_raises_temporary_error(self, mock_execute):
        """last.fm client raises temporary error when scrobbles tag is missing."""
        client = LastFMClient.__new__(LastFMClient)
        client.network = MagicMock()
        client.network._get_ws_auth.return_value = ("api_key", "api_secret", "session_key")
        client.network.is_caching_enabled.return_value = False
        track = Track(title="Test Track", artist="Artist", duration_ms=180000)

        xml_missing = minidom.parseString('<lfm status="ok"><other/></lfm>')
        mock_execute.return_value = xml_missing
        with self.assertRaises(LastFMTemporaryError) as ctx:
            client.scrobble(track, timestamp=1700000000)
        self.assertIn("missing <scrobbles> tag", str(ctx.exception))

    @patch("src.lastfm_client.pylast._Request")
    def test_lastfm_client_scrobble_treats_http_server_error_as_temporary(self, mock_request_cls):
        """http 5xx from pylast is a transient outage, not a fatal bug."""
        mock_request_cls.return_value.execute.side_effect = pylast.WSError(
            None, 503, "Connection to the API failed with HTTP code 503"
        )
        client = LastFMClient.__new__(LastFMClient)
        client.network = MagicMock()
        with self.assertRaises(LastFMTemporaryError):
            client.scrobble(Track(title="Track", artist="Artist"), timestamp=1700000000)

    @patch("src.lastfm_client.pylast._Request")
    def test_lastfm_client_scrobble_maps_auth_codes_to_auth_error(self, mock_request_cls):
        """auth codes 4, 9, and 10 must stop cleanly instead of looking like bugs."""
        for status in ("4", "9", "10"):
            with self.subTest(status=status):
                mock_request_cls.return_value.execute.side_effect = pylast.WSError(
                    None, status, "Authentication failed"
                )
                client = LastFMClient.__new__(LastFMClient)
                client.network = MagicMock()
                with self.assertRaises(LastFMAuthError):
                    client.scrobble(Track(title="Track", artist="Artist"), timestamp=1700000000)

    def test_fatal_auth_error_exits_with_status_1(self):
        """fatal authentication error halts process with exit code 1."""
        cfg = AppConfig(
            lastfm=LastFMConfig(api_key="k", api_secret="s", username="u"),
            spotify=SpotifyConfig(),
            engine=EngineConfig(mode="realistic"),
            system=SystemConfig(data_dir=Path(self.temp_dir.name)),
        )
        track = Track(title="Song", artist="Artist", duration_ms=180000)
        qm = QueueManager(tracks=[track], tracker=self.tracker, shuffle=False, loop=False)
        stop_event = threading.Event()
        mock_lfm = MagicMock()
        mock_lfm.scrobble.side_effect = LastFMAuthError("Session expired")

        engine = ScrobblerEngine(
            config=cfg,
            lastfm=mock_lfm,
            spotify=None,
            queue=qm,
            tracker=self.tracker,
            stop_event=stop_event,
        )

        with self.assertRaises(SystemExit) as ctx:
            with patch.object(stop_event, "wait", return_value=False):
                engine.run()
        self.assertEqual(ctx.exception.code, 1)

    def test_periodic_refresh_resilient_to_unexpected_parser_error(self):
        """unexpected refresh errors back off instead of crashing the engine."""
        cfg = AppConfig(
            lastfm=LastFMConfig(api_key="k", api_secret="s", username="u"),
            spotify=SpotifyConfig(sources=["https://open.spotify.com/playlist/test"], refresh_interval_hours=12.0),
            engine=EngineConfig(mode="realistic"),
            system=SystemConfig(data_dir=Path(self.temp_dir.name)),
        )
        track = Track(title="Song", artist="Artist", duration_ms=180000)
        qm = QueueManager(tracks=[track], tracker=self.tracker, shuffle=False, loop=False)
        stop_event = threading.Event()
        mock_spotify = MagicMock()
        mock_spotify.fetch_sources.side_effect = ValueError("invalid literal for int(): 'corrupt'")

        engine = ScrobblerEngine(
            config=cfg,
            lastfm=self.mock_lfm,
            spotify=mock_spotify,
            queue=qm,
            tracker=self.tracker,
            stop_event=stop_event,
        )

        now = time.time()
        # 13 hours ago triggers refresh
        engine.last_refresh_time = now - (13 * 3600)

        engine._check_periodic_refresh()

        # back off next refresh by 15 minutes
        expected_backoff = now - (12 * 3600) + 900
        self.assertAlmostEqual(engine.last_refresh_time, expected_backoff, delta=5.0)

    def test_shutdown_before_scrobble_does_not_commit_progress(self):
        """stopping before scrobble threshold preserves queue index."""
        cfg = AppConfig(
            lastfm=LastFMConfig(api_key="k", api_secret="s", username="u"),
            spotify=SpotifyConfig(),
            engine=EngineConfig(mode="realistic"),
            system=SystemConfig(data_dir=Path(self.temp_dir.name)),
        )
        tracks = [
            Track(title="Track 1", artist="Artist 1", duration_ms=180000),
            Track(title="Track 2", artist="Artist 2", duration_ms=180000),
        ]
        qm = QueueManager(tracks=tracks, tracker=self.tracker, shuffle=False, loop=False)
        initial_state_index = self.tracker.get_state("queue_index")

        stop_event = threading.Event()

        # simulate stop event during scrobble threshold wait
        def mock_wait(timeout=None):
            stop_event.set()
            return True

        with patch.object(stop_event, "wait", side_effect=mock_wait):
            engine = ScrobblerEngine(
                config=cfg,
                lastfm=self.mock_lfm,
                spotify=None,
                queue=qm,
                tracker=self.tracker,
                stop_event=stop_event,
            )
            engine.run()

        self.assertEqual(len(self.mock_lfm.scrobbles), 0)
        # queue index in sqlite unchanged
        self.assertEqual(self.tracker.get_state("queue_index"), initial_state_index)
        self.assertIsNotNone(engine.pending_track)
        self.assertEqual(engine.pending_track.title, "Track 1")

    def test_shutdown_after_scrobble_commits_progress(self):
        """stopping after scrobble commits queue progress."""
        cfg = AppConfig(
            lastfm=LastFMConfig(api_key="k", api_secret="s", username="u"),
            spotify=SpotifyConfig(),
            engine=EngineConfig(mode="realistic"),
            system=SystemConfig(data_dir=Path(self.temp_dir.name)),
        )
        tracks = [
            Track(title="Track 1", artist="Artist 1", duration_ms=180000),
            Track(title="Track 2", artist="Artist 2", duration_ms=180000),
        ]
        qm = QueueManager(tracks=tracks, tracker=self.tracker, shuffle=False, loop=False)

        stop_event = threading.Event()
        wait_calls = []

        # complete first wait and stop during playback wait
        def mock_wait(timeout=None):
            wait_calls.append(timeout)
            if len(wait_calls) == 1:
                return False
            stop_event.set()
            return True

        with patch.object(stop_event, "wait", side_effect=mock_wait):
            engine = ScrobblerEngine(
                config=cfg,
                lastfm=self.mock_lfm,
                spotify=None,
                queue=qm,
                tracker=self.tracker,
                stop_event=stop_event,
            )
            engine.run()

        self.assertEqual(len(self.mock_lfm.scrobbles), 1)
        # queue index committed to sqlite
        self.assertEqual(self.tracker.get_state("queue_index"), "1")
        self.assertIsNone(engine.pending_track)

    def test_future_persisted_cursor_is_clamped_on_startup(self):
        """future cursor on startup is clamped to current time."""
        now = int(time.time())
        self.tracker.set_state("virtual_timeline_cursor", str(now + int(2.7 * 86400)))
        cfg = AppConfig(
            lastfm=LastFMConfig(api_key="k", api_secret="s", username="u"),
            spotify=SpotifyConfig(),
            engine=EngineConfig(mode="max_limit", max_daily_scrobbles=2750),
            system=SystemConfig(data_dir=Path(self.temp_dir.name)),
        )
        track = Track(title="Song", artist="Artist", duration_ms=200000)
        qm = QueueManager(tracks=[track], tracker=self.tracker, shuffle=False, loop=False)
        stop_event = threading.Event()
        engine = ScrobblerEngine(
            config=cfg,
            lastfm=self.mock_lfm,
            spotify=None,
            queue=qm,
            tracker=self.tracker,
            stop_event=stop_event,
        )
        self.assertLessEqual(engine.virtual_timeline_cursor, int(time.time()))

        waits = []
        with patch.object(stop_event, "wait", side_effect=lambda timeout=None: waits.append(timeout) or False):
            engine._execute_max_limit_step(track)

        self.assertEqual(len(self.mock_lfm.scrobbles), 1)
        self.assertLessEqual(self.mock_lfm.scrobbles[-1][1], int(time.time()))
        self.assertTrue(all(w < 3600 for w in waits), f"unexpected long wait: {waits}")


if __name__ == "__main__":
    unittest.main()
