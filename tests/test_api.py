"""Tests for the Trimlight API client."""

import base64
import hashlib
import hmac
import logging
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from custom_components.trimlight_edge.api import (
    TrimlightApi,
    TrimlightApiError,
    TrimlightAuthError,
    mask_id,
    redact_device_ids,
)


def _mock_response(json_value):
    """Return a mocked aiohttp response with the given JSON body."""
    resp = AsyncMock()
    resp.raise_for_status = MagicMock()  # Sync method in aiohttp.
    resp.json = AsyncMock(return_value=json_value)
    return resp


@pytest.fixture(autouse=True, name="sleep_mock")
def _no_sleep():
    """Make retry backoff and rate-limit delays instant during tests.

    Yields the mock so tests can assert on the delays that would have been
    slept — otherwise the backoff/spacing logic would be entirely unverified.
    """
    with patch("custom_components.trimlight_edge.api.asyncio.sleep", AsyncMock()) as mock:
        yield mock


@pytest.fixture
def api():
    """Return a TrimlightApi instance with a mocked session."""
    session = MagicMock()
    return TrimlightApi("my_client", "my_secret", session)


class TestBuildHeaders:
    """Tests for the HMAC-SHA256 auth header generation."""

    def test_contains_required_keys(self, api):
        headers = api._build_headers()
        assert "authorization" in headers
        assert "S-ClientId" in headers
        assert "S-Timestamp" in headers
        assert "Content-Type" in headers

    def test_client_id_in_header(self, api):
        headers = api._build_headers()
        assert headers["S-ClientId"] == "my_client"

    def test_timestamp_is_numeric_string(self, api):
        headers = api._build_headers()
        assert headers["S-Timestamp"].isdigit()

    def test_token_is_valid_base64(self, api):
        headers = api._build_headers()
        base64.b64decode(headers["authorization"])  # Should not raise.

    def test_token_matches_hmac_computation(self, api):
        with patch("time.time", return_value=1713166849.256):
            headers = api._build_headers()

        timestamp = headers["S-Timestamp"]
        message = f"Trimlight|my_client|{timestamp}"
        expected_sig = hmac.new(
            b"my_secret", message.encode(), hashlib.sha256
        ).digest()
        expected_token = base64.b64encode(expected_sig).decode()
        assert headers["authorization"] == expected_token


class TestRequest:
    """Tests for the underlying _request method."""

    @pytest.mark.asyncio
    async def test_raises_on_nonzero_code(self, api):
        mock_resp = _mock_response({"code": 10001, "desc": "auth error"})
        api._session.request = AsyncMock(return_value=mock_resp)

        with pytest.raises(TrimlightApiError, match="10001"):
            await api._request("GET", "/some/path")

    @pytest.mark.asyncio
    async def test_returns_payload_on_success(self, api):
        mock_resp = _mock_response(
            {"code": 0, "desc": "success", "payload": {"key": "value"}}
        )
        api._session.request = AsyncMock(return_value=mock_resp)

        result = await api._request("GET", "/some/path")
        assert result == {"key": "value"}

    @pytest.mark.asyncio
    async def test_returns_none_when_no_payload(self, api):
        mock_resp = _mock_response({"code": 0, "desc": "success"})
        api._session.request = AsyncMock(return_value=mock_resp)

        result = await api._request("POST", "/some/path")
        assert result is None

    @pytest.mark.asyncio
    async def test_wraps_network_error(self, api):
        api._session.request = AsyncMock(
            side_effect=aiohttp.ClientError("connection refused")
        )

        with pytest.raises(TrimlightApiError, match="connection refused"):
            await api._request("GET", "/some/path")

    @pytest.mark.asyncio
    async def test_wraps_timeout(self, api):
        api._session.request = AsyncMock(side_effect=TimeoutError())

        # str() of a bare TimeoutError is empty; the message must still say
        # what went wrong rather than ending in "failed: ".
        with pytest.raises(TrimlightApiError, match="failed: TimeoutError"):
            await api._request("GET", "/some/path")

    @pytest.mark.asyncio
    async def test_wraps_http_error_status(self, api):
        mock_resp = _mock_response(None)
        mock_resp.raise_for_status = MagicMock(
            side_effect=aiohttp.ClientResponseError(
                request_info=MagicMock(), history=(), status=502
            )
        )
        api._session.request = AsyncMock(return_value=mock_resp)

        with pytest.raises(TrimlightApiError):
            await api._request("GET", "/some/path")

    @pytest.mark.asyncio
    async def test_wraps_invalid_json(self, api):
        mock_resp = _mock_response(None)
        mock_resp.json = AsyncMock(side_effect=ValueError("not JSON"))
        api._session.request = AsyncMock(return_value=mock_resp)

        with pytest.raises(TrimlightApiError, match="not JSON"):
            await api._request("GET", "/some/path")

    @pytest.mark.asyncio
    async def test_retries_transient_5xx_then_succeeds(self, api, sleep_mock):
        """A transient 502 should be retried and recover within the same call."""
        bad = _mock_response(None)
        bad.raise_for_status = MagicMock(
            side_effect=aiohttp.ClientResponseError(
                request_info=MagicMock(), history=(), status=502
            )
        )
        good = _mock_response({"code": 0, "payload": {"ok": True}})
        api._session.request = AsyncMock(side_effect=[bad, good])

        result = await api._request("GET", "/some/path")
        assert result == {"ok": True}
        assert api._session.request.call_count == 2
        # The one retry waited out the base backoff.
        slept = [c.args[0] for c in sleep_mock.await_args_list]
        assert 0.5 in slept

    @pytest.mark.asyncio
    async def test_retries_exhausted_raises(self, api, sleep_mock):
        """Persistent transient errors raise after the attempt budget is spent."""
        bad = _mock_response(None)
        bad.raise_for_status = MagicMock(
            side_effect=aiohttp.ClientResponseError(
                request_info=MagicMock(), history=(), status=503
            )
        )
        api._session.request = AsyncMock(return_value=bad)

        with pytest.raises(TrimlightApiError):
            await api._request("GET", "/some/path")
        assert api._session.request.call_count == 3
        # Exponential backoff between the three attempts: 0.5s then 1.0s,
        # and no backoff after the final failure.
        slept = [c.args[0] for c in sleep_mock.await_args_list]
        assert slept.count(0.5) == 1
        assert slept.count(1.0) == 1
        assert 2.0 not in slept

    @pytest.mark.asyncio
    async def test_requests_are_rate_limit_spaced(self, api, sleep_mock):
        """Back-to-back requests must wait out the minimum spacing."""
        good = _mock_response({"code": 0, "payload": {}})
        api._session.request = AsyncMock(return_value=good)

        await api._request("GET", "/some/path")
        await api._request("GET", "/some/path")

        # The second request starts within the min interval of the first, so
        # it sleeps out the remainder (something in (0, 0.3]).
        spacing = [c.args[0] for c in sleep_mock.await_args_list if 0 < c.args[0] <= 0.3]
        assert spacing

    @pytest.mark.asyncio
    async def test_does_not_retry_client_4xx(self, api):
        """A 4xx is deterministic and must fail fast without retrying."""
        bad = _mock_response(None)
        bad.raise_for_status = MagicMock(
            side_effect=aiohttp.ClientResponseError(
                request_info=MagicMock(), history=(), status=400
            )
        )
        api._session.request = AsyncMock(return_value=bad)

        with pytest.raises(TrimlightApiError):
            await api._request("GET", "/some/path")
        assert api._session.request.call_count == 1

    @pytest.mark.asyncio
    async def test_does_not_retry_api_result_code(self, api):
        """A non-zero API result code (e.g. device offline) is not retried."""
        mock_resp = _mock_response({"code": 10008, "desc": "Device is offline"})
        api._session.request = AsyncMock(return_value=mock_resp)

        with pytest.raises(TrimlightApiError, match="10008"):
            await api._request("POST", "/v1/oauth/resources/device/get")
        assert api._session.request.call_count == 1

    @pytest.mark.asyncio
    async def test_raises_on_non_dict_response(self, api):
        mock_resp = _mock_response(["unexpected", "list"])
        api._session.request = AsyncMock(return_value=mock_resp)

        with pytest.raises(TrimlightApiError, match="Unexpected response"):
            await api._request("GET", "/some/path")

    @pytest.mark.asyncio
    async def test_auth_error_code_raises_auth_error(self, api):
        """A credential-rejection code raises the auth subclass for reauth."""
        mock_resp = _mock_response({"code": 10001, "desc": "auth error"})
        api._session.request = AsyncMock(return_value=mock_resp)

        with pytest.raises(TrimlightAuthError, match="10001"):
            await api._request("GET", "/some/path")

    @pytest.mark.asyncio
    async def test_failed_request_still_stamps_rate_limit(self, api):
        api._session.request = AsyncMock(side_effect=aiohttp.ClientError("boom"))

        with pytest.raises(TrimlightApiError):
            await api._request("GET", "/some/path")
        assert api._last_request_time > 0.0

    @pytest.mark.asyncio
    async def test_api_error_carries_result_code(self, api):
        """Callers can branch on the API result code without parsing the message."""
        mock_resp = _mock_response(
            {"code": 12006, "desc": "Device data could not be parsed."}
        )
        api._session.request = AsyncMock(return_value=mock_resp)

        with pytest.raises(TrimlightApiError) as err:
            await api._request("POST", "/v1/oauth/resources/device/get")
        assert err.value.code == 12006
        assert "12006" in str(err.value)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("code", [10001, 10002, 12001])
    async def test_every_credential_rejection_raises_auth_error(self, api, code):
        """Each code meaning "bad credentials" must trigger re-authentication.

        Regression test: only 10001 was recognised, so a live account hitting
        "API error 12001: Invalid API authentication" was treated as a
        transient failure and retried forever instead of asking the user for
        the credentials again.
        """
        mock_resp = _mock_response({"code": code, "desc": "auth rejected"})
        api._session.request = AsyncMock(return_value=mock_resp)

        with pytest.raises(TrimlightAuthError) as err:
            await api._request("GET", "/some/path")
        assert err.value.code == code

    @pytest.mark.asyncio
    async def test_auth_error_carries_result_code(self, api):
        mock_resp = _mock_response({"code": 10001, "desc": "auth error"})
        api._session.request = AsyncMock(return_value=mock_resp)

        with pytest.raises(TrimlightAuthError) as err:
            await api._request("GET", "/some/path")
        assert err.value.code == 10001

    @pytest.mark.asyncio
    async def test_transport_error_has_no_result_code(self, api):
        """Only an API result code populates ``code``; transport errors don't."""
        api._session.request = AsyncMock(side_effect=aiohttp.ClientError("boom"))

        with pytest.raises(TrimlightApiError) as err:
            await api._request("GET", "/some/path")
        assert err.value.code is None

    @pytest.mark.asyncio
    async def test_debug_log_traces_the_command_and_its_answer(self, api, caplog):
        """A command the cloud accepts but the lights ignore must be traceable.

        The cloud answers success for commands that change nothing visible, so
        the only way to tell that from a command never being sent is a record
        of what went out and how it was answered. Logs get pasted into bug
        reports, so the record must carry none of the request's credentials:
        not the secret, and not the headers either, which hold the client id
        and a token signed with the secret.
        """
        mock_resp = _mock_response({"code": 0, "desc": "success"})
        api._session.request = AsyncMock(return_value=mock_resp)

        with caplog.at_level(logging.DEBUG, logger="custom_components.trimlight_edge.api"):
            await api.view_effect("device_123", 7)

        assert "/v1/oauth/resources/device/effect/view" in caplog.text
        assert "'id': 7" in caplog.text
        assert "code 0 (success)" in caplog.text

        sent_headers = api._session.request.call_args.kwargs["headers"]
        assert sent_headers["authorization"] not in caplog.text
        assert "my_secret" not in caplog.text
        assert "my_client" not in caplog.text
        for header_name in sent_headers:
            assert header_name.lower() not in caplog.text.lower()
        # The controller's id is masked too; the request itself is not.
        assert "device_123" not in caplog.text
        assert "'deviceId': '…_123'" in caplog.text
        sent_body = api._session.request.call_args.kwargs["json"]
        assert sent_body["deviceId"] == "device_123"


class TestMaskId:
    """Ids are shortened wherever they reach a log, a message or a title."""

    def test_keeps_only_the_last_four_characters(self):
        assert mask_id("0123456789abcdef4e2a") == "…4e2a"

    def test_leaves_a_short_id_alone(self):
        assert mask_id("dev1") == "dev1"

    def test_masks_the_id_in_a_copy_of_a_body(self):
        body = {"deviceId": "device_123", "payload": {"id": 7}}
        assert redact_device_ids(body) == {
            "deviceId": "…_123",
            "payload": {"id": 7},
        }
        assert body["deviceId"] == "device_123"

    def test_passes_through_anything_without_an_id(self):
        assert redact_device_ids({"page": 1}) == {"page": 1}
        assert redact_device_ids(None) is None


class TestCurrentDate:
    """Tests for the currentDate payload helper."""

    def test_field_mapping(self):
        # 2026-06-14 is a Sunday — API expects SUNDAY=1.
        fake_now = datetime(2026, 6, 14, 10, 30, 5)
        with patch(
            "custom_components.trimlight_edge.api.dt_util.now", return_value=fake_now
        ):
            result = TrimlightApi._current_date()

        assert result == {
            "year": 26,
            "month": 6,
            "day": 14,
            "weekday": 1,
            "hours": 10,
            "minutes": 30,
            "seconds": 5,
        }

    def test_weekday_saturday(self):
        # 2026-06-13 is a Saturday — API expects SATURDAY=7.
        fake_now = datetime(2026, 6, 13)
        with patch(
            "custom_components.trimlight_edge.api.dt_util.now", return_value=fake_now
        ):
            assert TrimlightApi._current_date()["weekday"] == 7

    def test_weekday_monday(self):
        # 2026-06-15 is a Monday — API expects MONDAY=2.
        fake_now = datetime(2026, 6, 15)
        with patch(
            "custom_components.trimlight_edge.api.dt_util.now", return_value=fake_now
        ):
            assert TrimlightApi._current_date()["weekday"] == 2


class TestGetDevices:
    """Tests for the get_devices method."""

    @pytest.mark.asyncio
    async def test_returns_device_list(self, api):
        devices = [{"deviceId": "abc", "name": "Front"}]
        mock_resp = _mock_response({"code": 0, "payload": {"data": devices}})
        api._session.request = AsyncMock(return_value=mock_resp)

        result = await api.get_devices()
        assert result == devices

    @pytest.mark.asyncio
    async def test_returns_empty_list_when_payload_missing(self, api):
        mock_resp = _mock_response({"code": 0, "desc": "success"})
        api._session.request = AsyncMock(return_value=mock_resp)

        result = await api.get_devices()
        assert result == []


class TestNotifyUpdateShadow:
    """Tests for the notify_update_shadow method."""

    @pytest.mark.asyncio
    async def test_swallows_api_error(self, api):
        """notify_update_shadow should not propagate errors — it's best-effort."""
        mock_resp = _mock_response({"code": 10001, "desc": "error"})
        api._session.request = AsyncMock(return_value=mock_resp)

        # Should not raise.
        await api.notify_update_shadow("device_123")

    @pytest.mark.asyncio
    async def test_swallows_network_error(self, api):
        """A transient network failure must not abort the poll cycle."""
        api._session.request = AsyncMock(side_effect=aiohttp.ClientError("down"))

        # Should not raise.
        await api.notify_update_shadow("device_123")

    @pytest.mark.asyncio
    async def test_best_effort_call_is_not_retried(self, api):
        """The discarded shadow notify must not run the retry ladder."""
        api._session.request = AsyncMock(side_effect=TimeoutError())

        await api.notify_update_shadow("device_123")
        assert api._session.request.call_count == 1

    @pytest.mark.asyncio
    async def test_says_whether_the_cloud_took_the_request(self, api):
        """The poll has to know whether the detail it reads next was asked for.

        When the request did not go through, the detail that follows may only
        repeat an older report, and nothing can be concluded from it about
        what the controller has done since.
        """
        api._session.request = AsyncMock(
            return_value=_mock_response({"code": 0, "desc": "success"})
        )
        assert await api.notify_update_shadow("device_123") is True

        api._session.request = AsyncMock(
            return_value=_mock_response({"code": 10007, "desc": "device offline"})
        )
        assert await api.notify_update_shadow("device_123") is False

        api._session.request = AsyncMock(side_effect=TimeoutError())
        assert await api.notify_update_shadow("device_123") is False


class TestSaveEffect:
    """Tests for the save_effect method."""

    @pytest.mark.asyncio
    async def test_returns_saved_id(self, api):
        mock_resp = _mock_response({"code": 0, "payload": {"id": 42}})
        api._session.request = AsyncMock(return_value=mock_resp)

        result = await api.save_effect("device_123", {"id": -1, "name": "Test"})
        assert result == {"id": 42}

    @pytest.mark.asyncio
    async def test_create_is_not_retried_on_timeout(self, api):
        """A timed-out create may have landed server-side; retrying it would
        leave a duplicate effect on the device."""
        api._session.request = AsyncMock(side_effect=TimeoutError())

        with pytest.raises(TrimlightApiError):
            await api.save_effect("device_123", {"id": -1, "name": "Test"})
        assert api._session.request.call_count == 1

    @pytest.mark.asyncio
    async def test_update_keeps_retry_policy(self, api):
        """Updating an existing effect id is idempotent and stays retried."""
        api._session.request = AsyncMock(side_effect=TimeoutError())

        with pytest.raises(TrimlightApiError):
            await api.save_effect("device_123", {"id": 5, "name": "Test"})
        assert api._session.request.call_count == 3


class TestDeleteEffect:
    """Tests for the delete_effect method."""

    @pytest.mark.asyncio
    async def test_posts_the_id_to_the_delete_endpoint(self, api):
        """The effect goes by its id, as API docs section 14 has it."""
        mock_resp = _mock_response({"code": 0, "desc": "success"})
        api._session.request = AsyncMock(return_value=mock_resp)

        assert await api.delete_effect("device_123", 7) is None

        api._session.request.assert_called_once()
        method, url = api._session.request.call_args.args
        assert method == "POST"
        assert url.endswith("/v1/oauth/resources/device/effect/delete")
        assert api._session.request.call_args.kwargs["json"] == {
            "deviceId": "device_123",
            "payload": {"id": 7},
        }

    @pytest.mark.asyncio
    async def test_is_not_sent_again_when_it_gets_no_answer(self, api):
        """A delete cannot be taken back, so it is never repeated blind.

        Whether the first one arrived is for the caller to read off the
        controller's effect list. A second request could not tell it, and
        nothing documents whose id that is once the effect has gone.
        """
        api._session.request = AsyncMock(side_effect=TimeoutError())

        with pytest.raises(TrimlightApiError) as raised:
            await api.delete_effect("device_123", 7)
        assert raised.value.code is None
        assert api._session.request.call_count == 1

    @pytest.mark.asyncio
    async def test_raises_what_the_cloud_refuses(self, api):
        mock_resp = _mock_response({"code": 12005, "desc": "The effect does not exist"})
        api._session.request = AsyncMock(return_value=mock_resp)

        with pytest.raises(TrimlightApiError, match="12005") as raised:
            await api.delete_effect("device_123", 7)
        assert raised.value.code == 12005


class TestSetOverlays:
    """Tests for the set_overlays method."""

    @pytest.mark.asyncio
    async def test_posts_the_whole_list(self, api):
        """The list goes out as API docs section 26 has it."""
        api._session.request = AsyncMock(
            return_value=_mock_response({"code": 0, "desc": "success"})
        )
        overlays = [
            {"overlayType": 1, "targetEffect": 2},
            {"overlayType": 0, "targetEffect": 5},
        ]

        assert await api.set_overlays("device_123", overlays) is None

        method, url = api._session.request.call_args.args
        assert method == "POST"
        assert url.endswith("/v1/oauth/resources/device/effect/overlay")
        assert api._session.request.call_args.kwargs["json"] == {
            "deviceId": "device_123",
            "payload": {"overlayEffects": overlays},
        }

    @pytest.mark.asyncio
    async def test_is_sent_again_when_it_gets_no_answer(self, api):
        """The same list twice leaves the controller as once does."""
        api._session.request = AsyncMock(side_effect=TimeoutError())

        with pytest.raises(TrimlightApiError):
            await api.set_overlays("device_123", [])
        assert api._session.request.call_count == 3


class TestBackup:
    """Tests for the backup methods (API docs sections 28 to 30)."""

    @pytest.mark.asyncio
    async def test_create_backup_posts_its_label(self, api):
        api._session.request = AsyncMock(
            return_value=_mock_response({"code": 0, "desc": "success"})
        )

        assert await api.create_backup("device_123", "2026-12-19 10:00:00 EST") is None

        method, url = api._session.request.call_args.args
        assert method == "POST"
        assert url.endswith("/v1/oauth/resources/device/data/backup")
        assert api._session.request.call_args.kwargs["json"] == {
            "deviceId": "device_123",
            "payload": {"backupTime": "2026-12-19 10:00:00 EST"},
        }

    @pytest.mark.asyncio
    async def test_get_backup_returns_what_the_cloud_holds(self, api):
        held = {"backupKey": "abc", "backupTime": "2026-12-19 10:00:00 EST"}
        api._session.request = AsyncMock(
            return_value=_mock_response({"code": 0, "desc": "success", "payload": held})
        )

        assert await api.get_backup("device_123") == held

        method, url = api._session.request.call_args.args
        assert method == "POST"
        assert url.endswith("/v1/oauth/resources/device/data/backup/get")
        assert api._session.request.call_args.kwargs["json"] == {
            "deviceId": "device_123"
        }

    @pytest.mark.asyncio
    async def test_get_backup_with_nothing_held_returns_none(self, api):
        api._session.request = AsyncMock(
            return_value=_mock_response({"code": 0, "desc": "success", "payload": None})
        )

        assert await api.get_backup("device_123") is None

    @pytest.mark.asyncio
    async def test_restore_backup_posts_the_key(self, api):
        api._session.request = AsyncMock(
            return_value=_mock_response({"code": 0, "desc": "success"})
        )

        assert await api.restore_backup("device_123", "abc") is None

        method, url = api._session.request.call_args.args
        assert method == "POST"
        assert url.endswith("/v1/oauth/resources/device/data/backup/restore")
        assert api._session.request.call_args.kwargs["json"] == {
            "deviceId": "device_123",
            "payload": {"backupKey": "abc"},
        }

    @pytest.mark.asyncio
    async def test_restore_is_not_sent_again_when_it_gets_no_answer(self, api):
        """A restore replaces what the controller holds, so it is never repeated blind."""
        api._session.request = AsyncMock(side_effect=TimeoutError())

        with pytest.raises(TrimlightApiError) as raised:
            await api.restore_backup("device_123", "abc")
        assert raised.value.code is None
        assert api._session.request.call_count == 1


class TestPreviewEffect:
    """Tests for the preview_effect method."""

    @pytest.mark.asyncio
    async def test_posts_the_pattern_to_the_preview_endpoint(self, api):
        """The pattern goes out as the API docs' sections 10 and 11 have it."""
        mock_resp = _mock_response({"code": 0, "desc": "success"})
        api._session.request = AsyncMock(return_value=mock_resp)
        pattern = {
            "category": 1,
            "mode": 1,
            "speed": 60,
            "brightness": 200,
            "pixels": [
                {"index": 0, "count": 4, "color": 16711680, "disable": False},
                {"index": 1, "count": 4, "color": 16777215, "disable": False},
            ],
        }

        assert await api.preview_effect("device_123", pattern) is None

        api._session.request.assert_called_once()
        method, url = api._session.request.call_args.args
        assert method == "POST"
        assert url.endswith("/v1/oauth/resources/device/effect/preview")
        assert api._session.request.call_args.kwargs["json"] == {
            "deviceId": "device_123",
            "payload": pattern,
        }

    @pytest.mark.asyncio
    async def test_keeps_the_retry_policy(self, api):
        """Showing the same pattern a second time changes nothing, so it is retried."""
        api._session.request = AsyncMock(side_effect=TimeoutError())

        with pytest.raises(TrimlightApiError):
            await api.preview_effect("device_123", {"category": 0, "mode": 42})
        assert api._session.request.call_count == 3

    @pytest.mark.asyncio
    async def test_raises_what_the_cloud_refuses(self, api):
        """A pattern the cloud does not take fails the call, with its code.

        Measured: a category other than 0 and 1 is answered with error 12999.
        """
        mock_resp = _mock_response({"code": 12999, "desc": "Internal API error"})
        api._session.request = AsyncMock(return_value=mock_resp)

        with pytest.raises(TrimlightApiError, match="12999") as raised:
            await api.preview_effect("device_123", {"category": 2, "mode": 0})
        assert raised.value.code == 12999
        assert api._session.request.call_count == 1
