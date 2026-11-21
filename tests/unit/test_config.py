import os
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config import AppConfig, ConfigError, load_config


class TestConfigValidation(unittest.TestCase):
    def setUp(self):
        # clean environment copy for isolated testing
        self.orig_env = {k: v for k, v in os.environ.items() if len(v) < 32000}

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)

    def test_default_config_parsing(self):
        """verify default assignments when environment variables are omitted."""
        # clear engine and spotify specific env vars
        for k in [
            "SCROBBLE_MODE",
            "CUSTOM_INTERVAL_SECONDS",
            "SHUFFLE",
            "LOOP",
            "UPDATE_NOW_PLAYING",
            "MAX_DAILY_SCROBBLES",
            "INTER_TRACK_PAUSE_MIN",
            "INTER_TRACK_PAUSE_MAX",
            "SPOTIFY_REFRESH_INTERVAL_HOURS",
        ]:
            os.environ.pop(k, None)

        cfg = AppConfig.from_env()

        self.assertEqual(cfg.engine.mode, "realistic")
        self.assertEqual(cfg.engine.custom_interval_seconds, 60)
        self.assertTrue(cfg.engine.shuffle)
        self.assertTrue(cfg.engine.loop)
        self.assertTrue(cfg.engine.update_now_playing)
        self.assertEqual(cfg.engine.max_daily_scrobbles, 2750)
        self.assertEqual(cfg.engine.inter_track_pause_min, 1.0)
        self.assertEqual(cfg.engine.inter_track_pause_max, 4.0)
        self.assertEqual(cfg.spotify.refresh_interval_hours, 12.0)

    def test_valid_custom_config_parsing(self):
        """verify custom valid settings are parsed accurately."""
        os.environ["SCROBBLE_MODE"] = "max_limit"
        os.environ["CUSTOM_INTERVAL_SECONDS"] = "45"
        os.environ["SHUFFLE"] = "false"
        os.environ["LOOP"] = "0"
        os.environ["UPDATE_NOW_PLAYING"] = "no"
        os.environ["MAX_DAILY_SCROBBLES"] = "2500"
        os.environ["INTER_TRACK_PAUSE_MIN"] = "2.5"
        os.environ["INTER_TRACK_PAUSE_MAX"] = "5.0"
        os.environ["SPOTIFY_REFRESH_INTERVAL_HOURS"] = "6.5"

        cfg = load_config()

        self.assertEqual(cfg.engine.mode, "max_limit")
        self.assertEqual(cfg.engine.custom_interval_seconds, 45)
        self.assertFalse(cfg.engine.shuffle)
        self.assertFalse(cfg.engine.loop)
        self.assertFalse(cfg.engine.update_now_playing)
        self.assertEqual(cfg.engine.max_daily_scrobbles, 2500)
        self.assertEqual(cfg.engine.inter_track_pause_min, 2.5)
        self.assertEqual(cfg.engine.inter_track_pause_max, 5.0)
        self.assertEqual(cfg.spotify.refresh_interval_hours, 6.5)

    def test_invalid_scrobble_mode_raises_config_error(self):
        """verify invalid scrobble_mode fails fast with actionable message."""
        os.environ["SCROBBLE_MODE"] = "turbo_blast"
        with self.assertRaises(ConfigError) as ctx:
            AppConfig.from_env()
        self.assertIn("Invalid SCROBBLE_MODE='turbo_blast'", str(ctx.exception))
        self.assertIn("Expected one of: realistic, max_limit, custom_interval", str(ctx.exception))

    def test_non_numeric_integer_fields_raise_config_error(self):
        """verify non-numeric values in integer fields raise configerror."""
        # non-numeric custom interval
        os.environ["CUSTOM_INTERVAL_SECONDS"] = "banana"
        with self.assertRaises(ConfigError) as ctx:
            AppConfig.from_env()
        self.assertIn("CUSTOM_INTERVAL_SECONDS", str(ctx.exception))
        os.environ.pop("CUSTOM_INTERVAL_SECONDS")

        # zero custom interval (must be positive)
        os.environ["CUSTOM_INTERVAL_SECONDS"] = "0"
        with self.assertRaises(ConfigError) as ctx:
            AppConfig.from_env()
        self.assertIn("CUSTOM_INTERVAL_SECONDS", str(ctx.exception))
        os.environ.pop("CUSTOM_INTERVAL_SECONDS")

        # negative custom interval
        os.environ["CUSTOM_INTERVAL_SECONDS"] = "-10"
        with self.assertRaises(ConfigError) as ctx:
            AppConfig.from_env()
        self.assertIn("CUSTOM_INTERVAL_SECONDS", str(ctx.exception))
        os.environ.pop("CUSTOM_INTERVAL_SECONDS")

        # non-numeric max daily scrobbles
        os.environ["MAX_DAILY_SCROBBLES"] = "unlimited"
        with self.assertRaises(ConfigError) as ctx:
            AppConfig.from_env()
        self.assertIn("MAX_DAILY_SCROBBLES", str(ctx.exception))
        os.environ.pop("MAX_DAILY_SCROBBLES")

        # exceeding max daily limit (2800 cap)
        os.environ["MAX_DAILY_SCROBBLES"] = "3500"
        with self.assertRaises(ConfigError) as ctx:
            AppConfig.from_env()
        self.assertIn("MAX_DAILY_SCROBBLES", str(ctx.exception))
        os.environ.pop("MAX_DAILY_SCROBBLES")

        # zero max daily limit
        os.environ["MAX_DAILY_SCROBBLES"] = "0"
        with self.assertRaises(ConfigError) as ctx:
            AppConfig.from_env()
        self.assertIn("MAX_DAILY_SCROBBLES", str(ctx.exception))

    def test_non_numeric_float_fields_raise_config_error(self):
        """verify non-numeric values in float fields raise configerror."""
        # non-numeric refresh interval
        os.environ["SPOTIFY_REFRESH_INTERVAL_HOURS"] = "never"
        with self.assertRaises(ConfigError) as ctx:
            AppConfig.from_env()
        self.assertIn("SPOTIFY_REFRESH_INTERVAL_HOURS", str(ctx.exception))
        os.environ.pop("SPOTIFY_REFRESH_INTERVAL_HOURS")

        # non-positive refresh interval
        os.environ["SPOTIFY_REFRESH_INTERVAL_HOURS"] = "0"
        with self.assertRaises(ConfigError) as ctx:
            AppConfig.from_env()
        self.assertIn("SPOTIFY_REFRESH_INTERVAL_HOURS", str(ctx.exception))
        os.environ.pop("SPOTIFY_REFRESH_INTERVAL_HOURS")

        # negative pause minimum
        os.environ["INTER_TRACK_PAUSE_MIN"] = "-2.0"
        with self.assertRaises(ConfigError) as ctx:
            AppConfig.from_env()
        self.assertIn("INTER_TRACK_PAUSE_MIN", str(ctx.exception))
        os.environ.pop("INTER_TRACK_PAUSE_MIN")

        # non-numeric pause maximum
        os.environ["INTER_TRACK_PAUSE_MAX"] = "fast"
        with self.assertRaises(ConfigError) as ctx:
            AppConfig.from_env()
        self.assertIn("INTER_TRACK_PAUSE_MAX", str(ctx.exception))

    def test_pause_min_greater_than_max_raises_config_error(self):
        """verify inter_track_pause_min > inter_track_pause_max raises configerror."""
        os.environ["INTER_TRACK_PAUSE_MIN"] = "10.0"
        os.environ["INTER_TRACK_PAUSE_MAX"] = "2.0"
        with self.assertRaises(ConfigError) as ctx:
            AppConfig.from_env()
        self.assertIn("cannot be greater than INTER_TRACK_PAUSE_MAX", str(ctx.exception))

    def test_boolean_nonsense_raises_config_error(self):
        """verify nonsense boolean string values fail fast."""
        for key in ["SHUFFLE", "LOOP", "UPDATE_NOW_PLAYING"]:
            os.environ[key] = "maybe"
            with self.assertRaises(ConfigError) as ctx:
                AppConfig.from_env()
            self.assertIn(f"Invalid boolean value for {key}", str(ctx.exception))
            os.environ.pop(key)

    def test_placeholder_credentials_resolve_to_none(self):
        """verify that template placeholders ('your_*', 'placeholder', empty strings) resolve to none."""
        os.environ["LASTFM_API_KEY"] = "your_lastfm_api_key"
        os.environ["LASTFM_API_SECRET"] = "your_lastfm_api_secret"
        os.environ["LASTFM_USERNAME"] = "your_lastfm_username"
        os.environ["LASTFM_SESSION_KEY"] = "your_session_key"
        os.environ["LASTFM_PASSWORD"] = "   "
        os.environ["SPOTIFY_CLIENT_ID"] = "placeholder_client_id"
        os.environ["SPOTIFY_CLIENT_SECRET"] = "YOUR_CLIENT_SECRET"

        cfg = AppConfig.from_env()

        self.assertIsNone(cfg.lastfm.api_key)
        self.assertIsNone(cfg.lastfm.api_secret)
        self.assertIsNone(cfg.lastfm.username)
        self.assertIsNone(cfg.lastfm.session_key)
        self.assertIsNone(cfg.lastfm.password)
        self.assertIsNone(cfg.spotify.client_id)
        self.assertIsNone(cfg.spotify.client_secret)

    @patch("src.config.load_dotenv")
    def test_real_credentials_containing_template_words_are_preserved(self, mock_dotenv):
        credentials = {
            "LASTFM_API_KEY": "real_your_api_key",
            "LASTFM_API_SECRET": "real_placeholder_secret",
            "LASTFM_USERNAME": "your_music_fan",
            "LASTFM_SESSION_KEY": "real_your_session_key",
            "LASTFM_PASSWORD": "my_placeholder_password",
            "SPOTIFY_CLIENT_ID": "real_your_client_id",
            "SPOTIFY_CLIENT_SECRET": "real_placeholder_client_secret",
            "YOUTUBE_API_KEY": "real_your_youtube_key",
        }
        with patch.dict(os.environ, credentials, clear=True):
            cfg = AppConfig.from_env()

        self.assertEqual(cfg.lastfm.api_key, credentials["LASTFM_API_KEY"])
        self.assertEqual(cfg.lastfm.api_secret, credentials["LASTFM_API_SECRET"])
        self.assertEqual(cfg.lastfm.username, credentials["LASTFM_USERNAME"])
        self.assertEqual(cfg.lastfm.session_key, credentials["LASTFM_SESSION_KEY"])
        self.assertEqual(cfg.lastfm.password, credentials["LASTFM_PASSWORD"])
        self.assertEqual(cfg.spotify.client_id, credentials["SPOTIFY_CLIENT_ID"])
        self.assertEqual(cfg.spotify.client_secret, credentials["SPOTIFY_CLIENT_SECRET"])
        self.assertEqual(cfg.sources.youtube_api_key, credentials["YOUTUBE_API_KEY"])

    @patch("src.config.load_dotenv")
    def test_session_key_present_with_username_none_boots_cleanly(self, mock_dotenv):
        """verify that configuration with session_key present but username omitted/none boots cleanly without attributeerror."""
        os.environ["LASTFM_API_KEY"] = "valid_api_key"
        os.environ["LASTFM_API_SECRET"] = "valid_api_secret"
        os.environ["LASTFM_SESSION_KEY"] = "valid_session_key"
        os.environ.pop("LASTFM_USERNAME", None)

        cfg = AppConfig.from_env()

        self.assertEqual(cfg.lastfm.api_key, "valid_api_key")
        self.assertEqual(cfg.lastfm.api_secret, "valid_api_secret")
        self.assertEqual(cfg.lastfm.session_key, "valid_session_key")
        self.assertIsNone(cfg.lastfm.username)


if __name__ == "__main__":
    unittest.main()
