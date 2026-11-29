import json
import logging
import os
import stat

import aiohttp
import pytest

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

from evohomeasync2 import SystemMode
from evohomeasync2.exceptions import ApiCallFailedError, AuthenticationFailedError, BadUserCredentialsError, InvalidSystemModeError
from tenacity import stop_after_attempt, wait_none

from evohome_helper import evohome_client
from evohome_helper.evohome_client import EvohomeService


async def test_get_location_uses_default_name(make_service, settings, evohome_factory):
    state = evohome_factory.complete_state(location_name="MyHome")
    service = make_service(config=replace(settings, evohome_location_name="MyHome"), locations=[state.location])

    loc = await service.get_location()

    assert loc is state.location


async def test_get_location_raises_for_missing_location(make_service, settings, evohome_factory):
    state = evohome_factory.complete_state(location_name="KnownLocation")
    service = make_service(config=replace(settings, evohome_location_name="unknown"), locations=[state.location])

    with pytest.raises(evohome_client.LocationNotFound):
        await service.get_location()


async def test_client_returns_existing_client(make_service):
    fake_client = object()
    service = make_service(client=fake_client)

    result = await service._get_client()

    assert result is fake_client


async def test_client_creates_and_initializes(monkeypatch, settings, tmp_path):
    mock_client = AsyncMock()
    monkeypatch.setattr("evohome_helper.evohome_client.EvohomeClient", lambda *a, **kw: mock_client)
    service = EvohomeService(replace(settings, evohome_token_cache_path=str(tmp_path / "tokens.json")))

    result = await service._get_client()

    mock_client.update.assert_awaited_once_with(dont_update_status=True)
    assert result is mock_client
    # a stalled server must not be able to block a request for aiohttp's 300s default
    assert service._websession.timeout.total == 30
    await service.close()


async def test_get_client_cleans_up_session_and_stays_unset_on_failure(monkeypatch, settings, tmp_path):
    created = []
    real_ctor = aiohttp.ClientSession

    def _spy_ctor(*a, **kw):
        session = real_ctor(*a, **kw)
        created.append(session)
        return session

    monkeypatch.setattr("aiohttp.ClientSession", _spy_ctor)

    mock_client = AsyncMock()
    # a non-transient error fails fast (no retries), and _get_client must clean up the session
    mock_client.update = AsyncMock(side_effect=BadUserCredentialsError("bad credentials", status=400))
    monkeypatch.setattr("evohome_helper.evohome_client.EvohomeClient", lambda *a, **kw: mock_client)

    service = EvohomeService(replace(settings, evohome_token_cache_path=str(tmp_path / "tokens.json")))

    with pytest.raises(BadUserCredentialsError):
        await service._get_client()

    assert service._client is None
    assert service._websession is None
    assert created and created[0].closed


async def test_token_manager_round_trips_tokens(tmp_path):
    cache_path = str(tmp_path / "tokens.json")

    async with aiohttp.ClientSession() as session:
        manager = evohome_client._TokenManager("user", "pass", session, cache_path)
        manager._access_token = "access"
        manager._access_token_expires = datetime.now(UTC) + timedelta(minutes=30)
        manager._refresh_token = "refresh"
        await manager.save_access_token()

        restored = evohome_client._TokenManager("user", "pass", session, cache_path)
        await restored.load_access_token()

    assert restored.access_token == "access"
    assert restored.refresh_token == "refresh"
    assert restored.is_token_valid()


async def test_token_cache_is_written_owner_only(tmp_path):
    cache_path = tmp_path / "tokens.json"

    async with aiohttp.ClientSession() as session:
        manager = evohome_client._TokenManager("user", "pass", session, str(cache_path))
        manager._access_token = "access"
        manager._access_token_expires = datetime.now(UTC) + timedelta(minutes=30)
        manager._refresh_token = "refresh"
        await manager.save_access_token()

    assert stat.S_IMODE(os.stat(cache_path).st_mode) == 0o600


async def test_token_manager_handles_missing_cache(tmp_path):
    async with aiohttp.ClientSession() as session:
        manager = evohome_client._TokenManager("user", "pass", session, str(tmp_path / "missing.json"))
        await manager.load_access_token()

    assert manager.access_token == ""
    assert not manager.is_token_valid()


async def test_token_cache_from_another_account_is_ignored(tmp_path):
    cache_path = str(tmp_path / "tokens.json")

    async with aiohttp.ClientSession() as session:
        manager = evohome_client._TokenManager("old-user", "pass", session, cache_path)
        manager._access_token = "access"
        manager._access_token_expires = datetime.now(UTC) + timedelta(minutes=30)
        manager._refresh_token = "refresh"
        await manager.save_access_token()

        # changed credentials must not keep authenticating as the old account
        other = evohome_client._TokenManager("new-user", "pass", session, cache_path)
        await other.load_access_token()

    assert other.access_token == ""
    assert not other.is_token_valid()


async def test_token_cache_without_account_binding_is_ignored(tmp_path):
    # a cache without an account binding (e.g. from an older version) cannot be attributed to an account
    cache_path = tmp_path / "tokens.json"
    cache_path.write_text(json.dumps({
        "access_token": "access",
        "access_token_expires": (datetime.now(UTC) + timedelta(minutes=30)).isoformat(),
        "refresh_token": "refresh",
    }))

    async with aiohttp.ClientSession() as session:
        manager = evohome_client._TokenManager("user", "pass", session, str(cache_path))
        await manager.load_access_token()

    assert manager.access_token == ""


async def test_token_manager_ignores_corrupt_cache(tmp_path):
    cache_path = tmp_path / "tokens.json"
    cache_path.write_text("not json")

    async with aiohttp.ClientSession() as session:
        manager = evohome_client._TokenManager("user", "pass", session, str(cache_path))
        await manager.load_access_token()

    assert manager.access_token == ""


@pytest.mark.skipif(os.geteuid() == 0, reason="root is not subject to file permissions")
async def test_token_manager_survives_unreadable_cache(tmp_path):
    # a permissions problem on /data must fall back to a fresh authentication,
    # not block startup forever
    cache_path = tmp_path / "tokens.json"
    cache_path.write_text("{}")
    cache_path.chmod(0)

    try:
        async with aiohttp.ClientSession() as session:
            manager = evohome_client._TokenManager("user", "pass", session, str(cache_path))
            await manager.load_access_token()
    finally:
        cache_path.chmod(0o600)  # let pytest clean up the tmp dir

    assert manager.access_token == ""
    assert not manager.is_token_valid()


async def test_retry_retries_transient_errors():
    calls = {"count": 0}

    @evohome_client._retry
    async def flaky():
        calls["count"] += 1
        if calls["count"] < 3:
            raise ApiCallFailedError("temporary failure")
        return "ok"

    flaky.retry.wait = wait_none()

    assert await flaky() == "ok"
    assert calls["count"] == 3


async def test_retry_logs_every_attempt_it_retries(caplog):
    # a retry that eventually succeeds must leave a trace of the flakiness
    calls = {"count": 0}

    @evohome_client._retry
    async def flaky():
        calls["count"] += 1
        if calls["count"] < 3:
            raise ApiCallFailedError("temporary failure")
        return "ok"

    flaky.retry.wait = wait_none()

    await flaky()

    retries = [record for record in caplog.records if record.levelno == logging.WARNING and record.message.startswith("Retrying")]
    assert len(retries) == 2
    assert "ApiCallFailedError: temporary failure" in retries[0].message


async def test_retry_gives_up_immediately_on_bad_credentials():
    calls = {"count": 0}

    @evohome_client._retry
    async def bad_creds():
        calls["count"] += 1
        raise BadUserCredentialsError("bad credentials", status=400)

    bad_creds.retry.wait = wait_none()

    with pytest.raises(BadUserCredentialsError):
        await bad_creds()

    assert calls["count"] == 1


@pytest.mark.parametrize("error", [ApiCallFailedError, AuthenticationFailedError])
async def test_retry_gives_up_immediately_on_rate_limit(error):
    # hammering an already-throttled API only deepens the throttle
    calls = {"count": 0}

    @evohome_client._retry
    async def throttled():
        calls["count"] += 1
        raise error("rate limited", status=429)

    throttled.retry.wait = wait_none()

    with pytest.raises(error):
        await throttled()

    assert calls["count"] == 1


async def test_retry_gives_up_immediately_on_permanent_request_errors():
    # InvalidSystemModeError subclasses ApiCallFailedError but can never succeed on retry
    calls = {"count": 0}

    @evohome_client._retry
    async def unsupported():
        calls["count"] += 1
        raise InvalidSystemModeError("unsupported system_mode")

    unsupported.retry.wait = wait_none()

    with pytest.raises(InvalidSystemModeError):
        await unsupported()

    assert calls["count"] == 1


async def test_set_system_mode_does_not_retry_an_unsupported_mode(make_service, evohome_factory):
    control_system = evohome_factory.control_system(allowed_modes=(SystemMode.AUTO, SystemMode.AWAY))
    service = make_service()

    with pytest.raises(InvalidSystemModeError):
        await service.set_system_mode(control_system, SystemMode.CUSTOM)

    assert control_system.set_mode.await_count == 1


# the following three tests pin that the service methods actually CARRY the retry
# decorator; removing @_retry from any of them must fail a test, not just weaken
# production resilience


async def test_set_system_mode_is_retried_on_transient_errors(monkeypatch, make_service, evohome_factory):
    monkeypatch.setattr(EvohomeService.set_system_mode.retry, "wait", wait_none())
    control_system = evohome_factory.control_system()
    control_system.set_mode.side_effect = [ApiCallFailedError("temporary failure", status=503), None]
    service = make_service()

    await service.set_system_mode(control_system, SystemMode.AWAY)

    assert control_system.set_mode.await_count == 2


async def test_update_location_is_retried_on_transient_errors(monkeypatch, make_service, evohome_factory):
    monkeypatch.setattr(EvohomeService._update_location.retry, "wait", wait_none())
    state = evohome_factory.complete_state()
    calls = {"count": 0}

    async def flaky_update():
        calls["count"] += 1
        if calls["count"] == 1:
            raise ApiCallFailedError("temporary failure", status=503)

    state.location.update = flaky_update
    service = make_service(locations=[state.location])

    assert await service.get_location() is state.location
    assert calls["count"] == 2


async def test_fetch_schedule_is_retried_on_transient_errors(monkeypatch, make_service, evohome_factory):
    monkeypatch.setattr(EvohomeService._fetch_schedule.retry, "wait", wait_none())
    state = evohome_factory.complete_state()
    state.zone.get_schedule.side_effect = [ApiCallFailedError("temporary failure", status=503), None]
    service = make_service(locations=[state.location])

    await service.get_location()

    assert state.zone.get_schedule.await_count == 2


async def test_fetch_schedule_tolerates_a_zone_without_a_schedule(make_service, evohome_factory):
    state = evohome_factory.complete_state(schedule=[])
    service = make_service(locations=[state.location])

    await service.get_location()

    state.zone.get_schedule.assert_awaited_once()
    assert state.zone.id in service._schedule_refresh_times  # not refetched every cycle


async def test_refresh_schedules_fetches_every_zone_before_reporting_a_failure(monkeypatch, make_service, evohome_factory):
    """A failing zone must neither abort nor leave detached the other zones' fetches, and
    only the failing zone is due again next cycle."""
    monkeypatch.setattr(EvohomeService._fetch_schedule.retry, "stop", stop_after_attempt(1))
    broken = evohome_factory.zone(name="broken")
    broken.get_schedule.side_effect = ApiCallFailedError("temporary failure", status=503)
    fine = evohome_factory.zone(name="fine")
    control_system = evohome_factory.control_system(zones=[broken, fine])
    location = evohome_factory.location(control_systems=[control_system])
    service = make_service(locations=[location])

    with pytest.raises(ApiCallFailedError):
        await service.get_location()

    fine.get_schedule.assert_awaited_once()
    assert fine.id in service._schedule_refresh_times
    assert broken.id not in service._schedule_refresh_times


async def test_retry_does_not_retry_unexpected_errors():
    calls = {"count": 0}

    @evohome_client._retry
    async def broken():
        calls["count"] += 1
        raise ValueError("bug")

    broken.retry.wait = wait_none()

    with pytest.raises(ValueError):
        await broken()

    assert calls["count"] == 1


async def test_get_location_skips_recently_fetched_schedules(make_service, evohome_factory):
    state = evohome_factory.complete_state()
    service = make_service(locations=[state.location])

    await service.get_location()
    await service.get_location()

    state.zone.get_schedule.assert_awaited_once()


async def test_get_location_refetches_schedules_after_refresh_interval(make_service, evohome_factory):
    state = evohome_factory.complete_state()
    service = make_service(locations=[state.location])

    await service.get_location()
    service._schedule_refresh_times[state.zone.id] -= evohome_client._SCHEDULE_REFRESH_INTERVAL.total_seconds()
    await service.get_location()

    assert state.zone.get_schedule.await_count == 2


async def test_close_invalidates_schedule_cache(make_service, evohome_factory):
    state = evohome_factory.complete_state()
    service = make_service(locations=[state.location])
    await service.get_location()

    await service.close()

    assert service._schedule_refresh_times == {}
