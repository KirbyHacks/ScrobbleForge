import logging
import threading
import time
from typing import Optional, Tuple
import pylast
from .models import Track

logger = logging.getLogger("scrobbler.lastfm")

LASTFM_MIN_SCROBBLE_DURATION_SEC = 30


class LastFMAuthError(Exception):
    """raised on authentication or session failure."""
    pass


class LastFMAuthTimeoutError(LastFMAuthError):
    """raised when web authorization times out."""
    pass


class LastFMAuthCancelledError(LastFMAuthError):
    """raised when web authorization is stopped by a shutdown signal."""
    pass


class LastFMRateLimitError(Exception):
    """raised when last.fm rate limits requests (code 29)."""
    pass


class LastFMTemporaryError(Exception):
    """raised on temporary network or server errors."""
    pass


class LastFMDailyLimitError(LastFMRateLimitError):
    """raised when the account has reached its daily scrobble limit."""
    pass


def _ws_error_kind(exc: pylast.WSError) -> str:
    """classify a last.fm error as auth, rate, temporary, or fatal."""
    status = str(getattr(exc, "status", ""))
    details = str(getattr(exc, "details", "")).lower()
    if status == "29" or "rate limit" in details:
        return "rate"
    if status in ("4", "9", "10") or "invalid session" in details:
        return "auth"
    try:
        http_status = int(status)
    except (TypeError, ValueError):
        http_status = 0
    if status in ("11", "16", "26") or http_status >= 500:
        return "temporary"
    return "fatal"


def initiate_web_auth(api_key: str, api_secret: str) -> Tuple[pylast.SessionKeyGenerator, str]:
    """starts a last.fm web authentication session and returns the generator and url."""
    network = pylast.LastFMNetwork(api_key=api_key.strip(), api_secret=api_secret.strip())
    skg = pylast.SessionKeyGenerator(network)
    auth_url = skg.get_web_auth_url()
    return skg, auth_url


def poll_web_auth(
    skg: pylast.SessionKeyGenerator,
    auth_url: str,
    stop_event: threading.Event,
    poll_interval: float = 6.0,
    timeout_seconds: float = 900.0,
) -> Tuple[str, str]:
    """polls last.fm until the user authorizes the app in their browser."""
    start_time = time.time()
    logger.info("Awaiting Last.fm browser approval...")

    while not stop_event.is_set():
        if time.time() - start_time >= timeout_seconds:
            raise LastFMAuthTimeoutError(
                f"Last.fm authorization timed out after {int(timeout_seconds / 60)} minutes without approval."
            )

        try:
            session_key, username = skg.get_web_auth_session_key_username(auth_url)
            if session_key and username:
                return str(session_key).strip(), str(username).strip()
        except pylast.WSError as exc:
            # code 14 means the user has not clicked authorize yet
            if str(exc.status) == "14" or "not been authorized" in str(exc.details).lower():
                pass
            elif _ws_error_kind(exc) in ("rate", "temporary"):
                logger.warning("Temporary authorization error: %s", exc)
            else:
                raise LastFMAuthError(
                    f"Last.fm authorization rejected with code {exc.status}: {exc.details}"
                ) from exc
        except (pylast.NetworkError, pylast.MalformedResponseError) as exc:
            logger.warning(f"Transient network error while checking authorization: {exc}")
        except Exception as exc:
            raise LastFMAuthError(f"Unexpected error during authorization: {exc}") from exc

        # wait using stop_event so we can stop immediately on shutdown
        if stop_event.wait(timeout=poll_interval):
            raise LastFMAuthCancelledError("Authorization cancelled by shutdown signal.")

    raise LastFMAuthCancelledError("Authorization cancelled by shutdown signal.")


class LastFMClient:
    """client for scrobbling and updating now playing on last.fm."""

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        username: Optional[str] = None,
        session_key: Optional[str] = None,
        password: Optional[str] = None,
    ):
        self.api_key = api_key.strip()
        self.api_secret = api_secret.strip()
        self.username = (username or "").strip() or None
        self.session_key = session_key.strip() if session_key else None
        self.password = password.strip() if password else None
        self.network: Optional[pylast.LastFMNetwork] = None

        self._authenticate()

    def _authenticate(self):
        if not self.api_key or not self.api_secret:
            raise LastFMAuthError("Missing LASTFM_API_KEY or LASTFM_API_SECRET.")

        if self.session_key:
            logger.info("Authenticating with Last.fm via session key.")
            try:
                self.network = pylast.LastFMNetwork(
                    api_key=self.api_key,
                    api_secret=self.api_secret,
                    session_key=self.session_key,
                )
            except Exception as e:
                raise LastFMAuthError(f"Failed to initialize session key: {e}") from e
        elif self.password and self.username:
            logger.info("Authenticating with Last.fm via password hash.")
            try:
                self.network = pylast.LastFMNetwork(
                    api_key=self.api_key,
                    api_secret=self.api_secret,
                    username=self.username,
                    password_hash=pylast.md5(self.password),
                )
            except pylast.WSError as e:
                kind = _ws_error_kind(e)
                if kind == "auth":
                    raise LastFMAuthError(f"Password authentication failed: {e.details}") from e
                if kind in ("rate", "temporary"):
                    raise LastFMTemporaryError(f"Password authentication temporarily unavailable ({e.status}): {e.details}") from e
                raise
            except (pylast.NetworkError, pylast.MalformedResponseError, OSError) as e:
                raise LastFMTemporaryError(f"Password authentication network error: {e}") from e
            except Exception as e:
                raise LastFMAuthError(f"Password authentication failed: {e}") from e
        else:
            raise LastFMAuthError("LASTFM_SESSION_KEY required. Run 'python auth_helper.py' to generate one.")

        self._verify_session_validity()

    def _verify_session_validity(self):
        """checks that the session key is valid before starting playback."""
        try:
            user = self.network.get_authenticated_user()
            if user is None:
                raise LastFMAuthError("Invalid session: No authenticated user returned.")
            try:
                auto_name = user.get_name()
                if not self.username and auto_name:
                    self.username = auto_name
                logger.info(f"Verified Last.fm session for user: '{self.username or auto_name or 'authenticated'}'")
            except (pylast.WSError, pylast.NetworkError, pylast.MalformedResponseError, OSError):
                raise
            except Exception as e:
                logger.warning(f"Could not retrieve Last.fm username: {e}")
        except pylast.WSError as e:
            status = str(getattr(e, "status", ""))
            details = str(getattr(e, "details", str(e)))
            kind = _ws_error_kind(e)
            if kind == "auth":
                raise LastFMAuthError(f"Last.fm authentication failed ({status or 'unknown'}): {details}") from e
            if kind in ("rate", "temporary"):
                raise LastFMTemporaryError(f"Last.fm service temporary error ({status}): {details}") from e
            # do not treat protocol or configuration errors as network failures
            raise
        except (pylast.NetworkError, pylast.MalformedResponseError, OSError) as e:
            raise LastFMTemporaryError(f"Network error during session verification: {e}") from e

    def update_now_playing(self, track: Track) -> bool:
        if not self.network:
            raise LastFMAuthError("Last.fm client is not authenticated.")

        scrobble_duration = max(LASTFM_MIN_SCROBBLE_DURATION_SEC, track.duration_sec)

        try:
            self.network.update_now_playing(
                artist=track.artist,
                title=track.title,
                album=track.album if track.album else None,
                album_artist=track.album_artist if track.album_artist else None,
                track_number=track.track_number,
                duration=scrobble_duration,
            )
            return True
        except pylast.WSError as e:
            kind = _ws_error_kind(e)
            if kind == "auth":
                raise LastFMAuthError(f"Now Playing authentication failed ({e.status}): {e.details}") from e
            if kind == "rate":
                raise LastFMRateLimitError(f"Now Playing rate limit exceeded: {e.details}") from e
            if kind == "temporary":
                logger.warning(f"Failed to update Now Playing: {e}")
                return False
            raise
        except (pylast.NetworkError, pylast.MalformedResponseError, OSError) as e:
            logger.warning(f"Failed to update Now Playing: {e}")
            return False

    def scrobble(self, track: Track, timestamp: Optional[int] = None) -> bool:
        if not self.network:
            raise LastFMAuthError("Last.fm client is not authenticated.")

        ts = timestamp if timestamp is not None else int(time.time())
        scrobble_duration = max(LASTFM_MIN_SCROBBLE_DURATION_SEC, track.duration_sec)

        params = {
            "artist[0]": track.artist,
            "track[0]": track.title,
            "timestamp[0]": str(ts),
            "duration[0]": str(scrobble_duration),
        }
        if track.album:
            params["album[0]"] = track.album
        if track.album_artist:
            params["albumArtist[0]"] = track.album_artist
        if track.track_number:
            params["trackNumber[0]"] = str(track.track_number)

        try:
            doc = pylast._Request(self.network, "track.scrobble", params).execute()
            if doc is None:
                raise LastFMTemporaryError("Empty XML response received from Last.fm.")

            # check if last.fm ignored the scrobble
            scrobbles_nodes = doc.getElementsByTagName("scrobbles")
            if not scrobbles_nodes:
                raise LastFMTemporaryError("[SCROBBLE] Malformed response: missing <scrobbles> tag")
            if len(scrobbles_nodes) != 1:
                raise LastFMTemporaryError("[SCROBBLE] Malformed response: multiple <scrobbles> tags")

            result = scrobbles_nodes[0]
            acknowledgements = result.getElementsByTagName("scrobble")
            if len(acknowledgements) != 1:
                raise LastFMTemporaryError("[SCROBBLE] Malformed response: expected one track acknowledgement")
            msg_nodes = acknowledgements[0].getElementsByTagName("ignoredMessage")
            if len(msg_nodes) != 1:
                raise LastFMTemporaryError("[SCROBBLE] Malformed response: expected one ignoredMessage")
            try:
                accepted = int(result.getAttribute("accepted"))
                ignored = int(result.getAttribute("ignored"))
                code = int(msg_nodes[0].getAttribute("code"))
            except (ValueError, TypeError) as exc:
                raise LastFMTemporaryError("[SCROBBLE] Malformed response: invalid acknowledgement counts or code") from exc

            if (accepted, ignored) == (1, 0) and code == 0:
                return True
            if (accepted, ignored) == (0, 1) and code > 0:
                node = msg_nodes[0]
                message = node.firstChild.nodeValue if node.firstChild else ""
                if code == 5:
                    raise LastFMDailyLimitError(message or "Daily scrobble limit exceeded")
                logger.warning(f"[IGNORED SCROBBLE] code {code}: {message}")
                return False
            raise LastFMTemporaryError("[SCROBBLE] Malformed response: inconsistent acknowledgement")
        except pylast.WSError as e:
            kind = _ws_error_kind(e)
            if kind == "rate":
                raise LastFMRateLimitError(f"Rate limit exceeded: {e.details}") from e
            if kind == "auth":
                raise LastFMAuthError(f"Authentication failed ({e.status}): {e.details}") from e
            if kind == "temporary":
                raise LastFMTemporaryError(f"Server error ({e.status}): {e.details}") from e
            raise
        except (pylast.NetworkError, pylast.MalformedResponseError) as e:
            raise LastFMTemporaryError(f"Network error: {e}") from e
