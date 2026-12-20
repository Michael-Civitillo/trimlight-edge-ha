"""Trimlight Edge API client.

Implements the Trimlight V2 OAuth API (HMAC-SHA256 auth).
All requests are serialized via an asyncio lock — the Trimlight server
returns error 20000 when it receives concurrent requests from the same client.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import time
from typing import Any

import aiohttp

from homeassistant.util import dt as dt_util

from .const import (
    API_AUTH_ERROR_CODES,
    API_BASE_URL,
    API_MAX_REQUEST_ATTEMPTS,
    API_REQUEST_MIN_INTERVAL,
    API_RETRY_BASE_BACKOFF,
)

_LOGGER = logging.getLogger(__name__)


class TrimlightApiError(Exception):
    """Raised when the Trimlight API returns a non-zero result code.

    ``code`` carries the API result code when the failure came back from a
    successful HTTP exchange, and is None for transport-level failures
    (network errors, timeouts, HTTP errors, unparseable bodies).
    """

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


class TrimlightAuthError(TrimlightApiError):
    """Raised when the API rejects the client credentials."""


def mask_id(value: Any) -> str:
    """Return an id shortened to its last four characters.

    For a controller's device id in logs and messages, and for the account's
    Client ID in the config entry's title. Users paste log lines into public
    bug reports, so the full ids stay out of them. The last four characters
    still tell two controllers, or two accounts, apart.
    """
    text = str(value)
    return "…" + text[-4:] if len(text) > 4 else text


def redact_device_ids(data: Any) -> Any:
    """Return a copy of a request body or device entry with its id masked."""
    if not isinstance(data, dict) or "deviceId" not in data:
        return data
    return {**data, "deviceId": mask_id(data["deviceId"])}


def _describe(err: Exception) -> str:
    """Return a readable description of a transport error.

    ``str()`` of a bare ``TimeoutError`` is empty, which left log lines
    ending in "failed: " with nothing after the colon.
    """
    return str(err) or type(err).__name__


def _is_retryable(err: Exception) -> bool:
    """Return True for transient transport errors worth retrying.

    Server-side 5xx and rate-limit (429) responses, timeouts, and connection
    errors are transient. Client errors (4xx) and unparseable bodies are not
    retried — they won't change on a repeat. API result-code errors (e.g. a
    device being offline) never reach here; they're raised after a successful
    HTTP exchange.
    """
    if isinstance(err, aiohttp.ClientResponseError):
        return err.status >= 500 or err.status == 429
    if isinstance(err, (TimeoutError, aiohttp.ClientError)):
        return True
    return False


class TrimlightApi:
    """Client for the Trimlight V2 OAuth API."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        session: aiohttp.ClientSession,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._session = session
        self._lock = asyncio.Lock()
        self._last_request_time: float = 0.0

    def _build_headers(self) -> dict[str, str]:
        """Build auth headers per the HMAC-SHA256 scheme.

        Token = base64(HMAC-SHA256("Trimlight|<clientId>|<timestamp>", clientSecret))
        """
        timestamp = int(time.time() * 1000)
        message = f"Trimlight|{self._client_id}|{timestamp}"
        sig = hmac.new(
            self._client_secret.encode(),
            message.encode(),
            hashlib.sha256,
        ).digest()
        token = base64.b64encode(sig).decode()
        return {
            "authorization": token,
            "S-ClientId": self._client_id,
            "S-Timestamp": str(timestamp),
            "Content-Type": "application/json",
        }

    async def _request(
        self,
        method: str,
        path: str,
        data: dict[str, Any] | None = None,
        attempts: int = API_MAX_REQUEST_ATTEMPTS,
    ) -> Any:
        """Make an authenticated request.

        Each HTTP exchange is serialized via a lock and rate-limited to prevent
        the Trimlight server from returning error 20000. The lock is held per
        attempt, not across the whole retry sequence: a retrying request waits
        out its backoff *without* the lock so it doesn't block other requests,
        and re-checks the rate-limit spacing when it re-acquires the lock.

        Transient transport errors (5xx, timeouts, dropped connections) are
        retried with exponential backoff up to ``attempts`` tries; everything
        else fails fast. Pass ``attempts=1`` for best-effort or non-idempotent
        calls that must not be retried.

        Raises TrimlightAuthError when the credentials are rejected, and
        TrimlightApiError on network failures, timeouts, HTTP errors,
        unparseable responses, and other non-zero API result codes.
        """
        url = f"{API_BASE_URL}{path}"
        result = None
        for attempt in range(attempts):
            async with self._lock:
                elapsed = time.monotonic() - self._last_request_time
                if elapsed < API_REQUEST_MIN_INTERVAL:
                    await asyncio.sleep(API_REQUEST_MIN_INTERVAL - elapsed)

                headers = self._build_headers()
                try:
                    async with asyncio.timeout(10):
                        resp = await self._session.request(
                            method, url, headers=headers, json=data
                        )
                        resp.raise_for_status()
                        result = await resp.json()
                    break
                except (aiohttp.ClientError, TimeoutError, ValueError) as err:
                    last_attempt = attempt == attempts - 1
                    if last_attempt or not _is_retryable(err):
                        raise TrimlightApiError(
                            f"Request to {path} failed: {_describe(err)}"
                        ) from err
                    _LOGGER.debug(
                        "Transient error on %s (attempt %d/%d), retrying: %s",
                        path, attempt + 1, attempts, _describe(err),
                    )
                finally:
                    # Stamp even on failure: the server may have processed the
                    # request, so the next one must still be spaced out.
                    self._last_request_time = time.monotonic()

            # Back off *outside* the lock so a failing request doesn't hold up
            # other requests (notably user on/off commands) behind its retry
            # waits. Reached only on a retryable, non-final attempt; success
            # breaks out of the loop and a hard failure raises above.
            await asyncio.sleep(API_RETRY_BASE_BACKOFF * 2**attempt)

        if not isinstance(result, dict):
            raise TrimlightApiError(f"Unexpected response from {path}: {result!r}")
        code = result.get("code")
        # The cloud can answer a command with success while the controller does
        # nothing visible, so a trace of what was sent, and how it was answered,
        # is the only way to tell that apart from a command never being sent.
        # The body carries no credentials: those travel in the headers. Its
        # device id is masked like every other log line's.
        _LOGGER.debug(
            "%s %s %s -> code %s (%s)",
            method,
            path,
            redact_device_ids(data),
            code,
            result.get("desc"),
        )
        if code in API_AUTH_ERROR_CODES:
            raise TrimlightAuthError(
                f"API auth error {code}: {result.get('desc', 'unknown')}",
                code=code,
            )
        if code != 0:
            raise TrimlightApiError(
                f"API error {code}: {result.get('desc', 'unknown')}", code=code
            )
        return result.get("payload")

    # ------------------------------------------------------------------ #
    # Device discovery                                                     #
    # ------------------------------------------------------------------ #

    async def get_devices(self) -> list[dict]:
        """Return all devices in the account."""
        payload = await self._request(
            "GET", "/v1/oauth/resources/devices", {"page": 0}
        )
        return (payload or {}).get("data") or []

    @staticmethod
    def _current_date() -> dict:
        """Return the current date/time dict the API expects.

        Uses Home Assistant's configured timezone rather than the host's:
        the two often differ (e.g. UTC containers), and this value drives
        the device clock and timer schedules.
        """
        now = dt_util.now()
        # API weekday: SUNDAY=1 … SATURDAY=7; Python isoweekday: MON=1 … SUN=7
        weekday = now.isoweekday() % 7 + 1
        return {
            "year": now.year - 2000,
            "month": now.month,
            "day": now.day,
            "weekday": weekday,
            "hours": now.hour,
            "minutes": now.minute,
            "seconds": now.second,
        }

    async def get_device(self, device_id: str) -> dict[str, Any] | None:
        """Return full detail for a single device (effects, schedules, etc.).

        Returns None if the API answers success without a payload; callers
        must treat that as a failed detail fetch.
        """
        return await self._request(
            "POST",
            "/v1/oauth/resources/device/get",
            {"deviceId": device_id, "currentDate": self._current_date()},
        )

    async def notify_update_shadow(self, device_id: str) -> bool:
        """Ask the device to push its latest shadow data before polling.

        Best-effort: a failure is swallowed and the request is never retried,
        since running the full retry ladder here would only stretch the poll
        cycle for nothing. Returns whether the cloud took the request, which
        is what tells a detail read after it from one that may only repeat an
        older report.
        """
        try:
            await self._request(
                "GET",
                "/v1/oauth/resources/device/notify-update-shadow",
                {"deviceId": device_id, "currentDate": self._current_date()},
                attempts=1,
            )
        except TrimlightApiError:
            return False  # Non-critical; best-effort
        return True

    # ------------------------------------------------------------------ #
    # Device control                                                       #
    # ------------------------------------------------------------------ #

    async def set_switch_state(self, device_id: str, state: int) -> None:
        """Set the switch state: 0=off, 1=manual, 2=timer."""
        await self._request(
            "POST",
            "/v1/oauth/resources/device/update",
            {"deviceId": device_id, "payload": {"switchState": state}},
        )

    async def view_effect(self, device_id: str, effect_id: int) -> None:
        """Activate a saved effect by its ID."""
        await self._request(
            "POST",
            "/v1/oauth/resources/device/effect/view",
            {"deviceId": device_id, "payload": {"id": effect_id}},
        )

    async def preview_effect(self, device_id: str, effect_payload: dict) -> None:
        """Show an effect on the strip without saving it on the device.

        ``effect_payload`` describes a built-in effect (category 0, with its
        ``pixelLen`` and ``reverse``) or a custom one (category 1, with its
        ``pixels``), per API docs sections 10 and 11.

        Only a controller that is on shows it. One that is off takes it as
        its current effect and stays dark, with the cloud answering success
        all the same (measured with scripts/trimlight_preview_probe.py).
        """
        await self._request(
            "POST",
            "/v1/oauth/resources/device/effect/preview",
            {"deviceId": device_id, "payload": effect_payload},
        )

    async def save_effect(self, device_id: str, effect_payload: dict) -> dict:
        """Save (create or update) an effect on the device.

        Set effect_payload["id"] = -1 to create new, or an existing ID to update.
        Returns the payload containing the saved effect's id.

        Creates are not retried: a timed-out create may have been processed
        server-side, and retrying it would leave a duplicate effect on the
        device. Updates are idempotent and keep the normal retry policy.
        """
        is_create = effect_payload.get("id", -1) == -1
        return await self._request(
            "POST",
            "/v1/oauth/resources/device/effect/save",
            {"deviceId": device_id, "payload": effect_payload},
            attempts=1 if is_create else API_MAX_REQUEST_ATTEMPTS,
        )

    async def delete_effect(self, device_id: str, effect_id: int) -> None:
        """Delete a saved effect from the device by its ID (API docs section 14).

        Like every command, the cloud answers this one with success whether
        or not the controller carries it out. The first long run of
        scripts/trimlight_lab.py left an effect behind that way, so the
        caller sends it only to a controller that is on, and reads the
        controller's effect list afterwards to see it gone.

        Sent once, like a create. A delete cannot be taken back, and whether
        an id whose effect has just gone can by then belong to another one
        is nothing the API documents. The list the caller reads says what a
        request that got no answer did, which a second request could not.
        """
        await self._request(
            "POST",
            "/v1/oauth/resources/device/effect/delete",
            {"deviceId": device_id, "payload": {"id": effect_id}},
            attempts=1,
        )

    async def set_overlays(
        self, device_id: str, overlays: list[dict[str, int]]
    ) -> None:
        """Set the snow and lightning played over saved effects (API docs section 26).

        ``overlays`` takes the place of the controller's whole list: each
        entry is an ``overlayType`` and the ``targetEffect`` it plays over,
        and an empty list takes every one away. Sending the same list twice
        leaves the controller as once does, so this keeps the normal retry
        policy. Like every command, it is answered with success whether or
        not the controller acts on it.
        """
        await self._request(
            "POST",
            "/v1/oauth/resources/device/effect/overlay",
            {"deviceId": device_id, "payload": {"overlayEffects": overlays}},
        )

    # ------------------------------------------------------------------ #
    # Backup                                                               #
    # ------------------------------------------------------------------ #

    async def create_backup(self, device_id: str, label: str) -> None:
        """Have Trimlight's cloud back a controller up (API docs section 28).

        The cloud keeps one backup for each controller, so this one takes the
        place of the one before it. ``label`` is the time it is made, written
        the way the API takes it (see ``backup.backup_label``). The cloud
        answers with success either way: ``get_backup`` tells whether it
        holds the backup.
        """
        await self._request(
            "POST",
            "/v1/oauth/resources/device/data/backup",
            {"deviceId": device_id, "payload": {"backupTime": label}},
        )

    async def get_backup(self, device_id: str) -> dict[str, Any] | None:
        """Return the backup the cloud holds for a controller (API docs section 29).

        Its ``backupKey``, which ``restore_backup`` takes, and its
        ``backupTime``. None when the cloud answers with nothing.
        """
        payload = await self._request(
            "POST",
            "/v1/oauth/resources/device/data/backup/get",
            {"deviceId": device_id},
        )
        return payload if isinstance(payload, dict) else None

    async def restore_backup(self, device_id: str, backup_key: str) -> None:
        """Put a controller back the way its backup has it (API docs section 30).

        Sent once, like a delete: it replaces what the controller holds, and
        what a restore that got no answer did is for the controller's own
        report to say, not for a second restore close behind it.
        """
        await self._request(
            "POST",
            "/v1/oauth/resources/device/data/backup/restore",
            {"deviceId": device_id, "payload": {"backupKey": backup_key}},
            attempts=1,
        )
