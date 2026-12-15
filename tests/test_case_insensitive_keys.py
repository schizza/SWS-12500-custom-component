"""Tests for case-insensitive matching of PWS / WU field names.

Stations disagree on the spelling of the same field: a VEVOR YT60233 sends ``uv`` and
``solarRadiation``, a Sencor SWS 12500 switched from ``UV`` to ``uv`` with a firmware
update. Covers what makes the integration indifferent to that:

- ``REMAP_ITEMS`` / ``PURGE_DATA`` hold lower-case keys only
- ``utils.remap_items`` looks the field name up in lower case
- ``WindyPush.push_data_to_windy`` purges fields regardless of their spelling
- the webhook handler end to end, from a mixed-case request to coordinator data
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from aiohttp.web_exceptions import HTTPUnauthorized
import pytest

from custom_components.sws12500 import WeatherDataUpdateCoordinator
from custom_components.sws12500.const import (
    API_ID,
    API_KEY,
    OUTSIDE_HUMIDITY,
    OUTSIDE_TEMP,
    POCASI_CZ_ENABLED,
    PURGE_DATA,
    REMAP_ITEMS,
    SENSORS_TO_LOAD,
    SOLAR_RADIATION,
    UV,
    WINDY_ENABLED,
    WINDY_LOGGER_ENABLED,
    WINDY_STATION_ID,
    WINDY_STATION_PW,
    WINDY_URL,
    WSLINK,
)
from custom_components.sws12500.utils import remap_items
from custom_components.sws12500.windy_func import WindyPush
from homeassistant.config_entries import current_entry
from homeassistant.core import HomeAssistant

# Payload of a VEVOR YT60233 as reported in the pull request that introduced the
# case-insensitive matching: lower-case ``uv`` and camelCase ``solarRadiation``.
VEVOR_PAYLOAD = {
    "dateutc": "2026-12-10 12:00:00",
    "baromin": "29.92",
    "tempf": "70.1",
    "humidity": "55",
    "dewptf": "53.2",
    "rainin": "0.0",
    "dailyrainin": "0.1",
    "winddir": "180",
    "windspeedmph": "3.4",
    "windgustmph": "5.6",
    "uv": "3",
    "solarRadiation": "512.4",
}


# ---------------------------------------------------------------------------
# Lookup tables
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "table"),
    [("REMAP_ITEMS", REMAP_ITEMS), ("PURGE_DATA", PURGE_DATA)],
)
def test_lookup_tables_hold_lowercase_keys_only(name: str, table) -> None:
    """A key with an upper-case letter could never match a lower-cased field name."""
    offending = [key for key in table if key != key.lower()]

    assert not offending, f"{name} must be lower-case only, found {offending}"


def test_remap_items_table_has_no_duplicate_spellings() -> None:
    """One entry per field - extra spellings are covered by the lower-case lookup."""
    assert "UV" not in REMAP_ITEMS
    assert "solarRadiation" not in REMAP_ITEMS
    assert REMAP_ITEMS["uv"] == UV
    assert REMAP_ITEMS["solarradiation"] == SOLAR_RADIATION


def test_purge_data_still_covers_credentials() -> None:
    """Station credentials must never be forwarded, whatever their spelling."""
    assert {"id", "password", "wsid", "wspw"} <= set(PURGE_DATA)


# ---------------------------------------------------------------------------
# remap_items
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["uv", "UV", "Uv", "uV"])
def test_remap_items_maps_uv_in_any_spelling(field: str) -> None:
    assert remap_items({field: "3"}) == {UV: "3"}


@pytest.mark.parametrize("field", ["solarradiation", "solarRadiation", "SolarRadiation", "SOLARRADIATION"])
def test_remap_items_maps_solar_radiation_in_any_spelling(field: str) -> None:
    assert remap_items({field: "512.4"}) == {SOLAR_RADIATION: "512.4"}


@pytest.mark.parametrize("field", sorted(REMAP_ITEMS))
def test_remap_items_maps_every_known_field_in_upper_case(field: str) -> None:
    """The rule applies to the whole table, not just the two reported fields."""
    assert remap_items({field.upper(): "1"}) == {REMAP_ITEMS[field]: "1"}


@pytest.mark.parametrize("field", sorted(REMAP_ITEMS))
def test_remap_items_keeps_mapping_lowercase_fields(field: str) -> None:
    """Stations that already worked keep working."""
    assert remap_items({field: "1"}) == {REMAP_ITEMS[field]: "1"}


def test_remap_items_maps_the_reported_vevor_payload() -> None:
    remapped = remap_items(VEVOR_PAYLOAD)

    assert remapped[UV] == "3"
    assert remapped[SOLAR_RADIATION] == "512.4"
    assert remapped[OUTSIDE_TEMP] == "70.1"
    assert remapped[OUTSIDE_HUMIDITY] == "55"
    # `dateutc` is not a sensor and must not leak into the coordinator data.
    assert "dateutc" not in remapped
    assert set(remapped) <= set(REMAP_ITEMS.values())


def test_remap_items_drops_unknown_fields_and_credentials() -> None:
    remapped = remap_items({"ID": "station", "PASSWORD": "secret", "Foo": "1", "tempf": "70"})

    assert remapped == {OUTSIDE_TEMP: "70"}


def test_remap_items_keeps_values_untouched() -> None:
    """Only the field name is normalized, never the reading."""
    assert remap_items({"UV": "MiXeD"}) == {UV: "MiXeD"}


def test_remap_items_last_spelling_wins_when_field_is_sent_twice() -> None:
    assert remap_items({"UV": "1", "uv": "2"}) == {UV: "2"}
    assert remap_items({"uv": "2", "UV": "1"}) == {UV: "1"}


def test_remap_items_handles_empty_payload() -> None:
    assert remap_items({}) == {}


# ---------------------------------------------------------------------------
# Windy forwarding
# ---------------------------------------------------------------------------


class _WindyResponse:
    """Stand-in for the aiohttp response context manager."""

    def __init__(self, body: str) -> None:
        self._body = body

    async def text(self) -> str:
        return self._body

    async def __aenter__(self) -> _WindyResponse:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _WindySession:
    """Records the single GET `push_data_to_windy` performs."""

    def __init__(self, body: str = "SUCCESS") -> None:
        self._body = body
        self.calls: list[dict[str, Any]] = []

    def get(self, url: str, *, params: dict[str, Any], headers: dict[str, str]) -> _WindyResponse:
        self.calls.append({"url": url, "params": dict(params), "headers": dict(headers)})
        return _WindyResponse(self._body)


def _make_windy(monkeypatch: pytest.MonkeyPatch) -> tuple[WindyPush, _WindySession]:
    """Return a WindyPush that is due to send, wired to a recording session."""
    entry = SimpleNamespace(
        options={
            WINDY_LOGGER_ENABLED: False,
            WINDY_STATION_ID: "windy-station",
            WINDY_STATION_PW: "windy-password",
        }
    )
    session = _WindySession()
    monkeypatch.setattr(
        "custom_components.sws12500.windy_func.async_get_clientsession",
        lambda *_args, **_kwargs: session,
    )

    windy = WindyPush(SimpleNamespace(), entry)  # type: ignore[arg-type]
    windy.next_update = datetime.now() - timedelta(seconds=1)
    return windy, session


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field",
    [
        "ID",
        "id",
        "Id",
        "PASSWORD",
        "password",
        "Password",
        "action",
        "ACTION",
        "rtfreq",
        "realtime",
        "dateutc",
        "dateUTC",
        "solarradiation",
        "solarRadiation",
        "indoortempf",
        "IndoorTempF",
        "indoorhumidity",
        "dailyrainin",
        "dailyRainIn",
        "wsid",
        "WSID",
        "wspw",
        "WSPW",
    ],
)
async def test_windy_purges_field_in_any_spelling(monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    windy, session = _make_windy(monkeypatch)

    await windy.push_data_to_windy({field: "station-value", "tempf": "70.1"})

    params = session.calls[0]["params"]
    # `id` is the one purged name Windy needs back - but as *our* station id.
    assert "station-value" not in params.values()
    assert [key for key in params if key.lower() == field.lower() and key != "id"] == []
    assert params["tempf"] == "70.1"


@pytest.mark.asyncio
async def test_windy_never_forwards_station_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """The station's ID / PASSWORD are Home Assistant's, not Windy's."""
    windy, session = _make_windy(monkeypatch)

    await windy.push_data_to_windy(
        {"ID": "ha-id", "PASSWORD": "ha-secret", "id": "ha-id-lower", "Password": "ha-secret-mixed", "tempf": "70.1"}
    )

    call = session.calls[0]
    assert call["url"] == WINDY_URL
    assert call["params"] == {"tempf": "70.1", "id": "windy-station", "time": "now"}
    assert call["headers"] == {"Authorization": "Bearer windy-password"}


@pytest.mark.asyncio
async def test_windy_forwards_the_reported_vevor_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    windy, session = _make_windy(monkeypatch)

    await windy.push_data_to_windy({"ID": "ha-id", "PASSWORD": "ha-secret", **VEVOR_PAYLOAD})

    assert session.calls[0]["params"] == {
        "baromin": "29.92",
        "tempf": "70.1",
        "humidity": "55",
        "dewptf": "53.2",
        "rainin": "0.0",
        "winddir": "180",
        "windspeedmph": "3.4",
        "windgustmph": "5.6",
        "uv": "3",
        "id": "windy-station",
        "time": "now",
    }


@pytest.mark.asyncio
async def test_windy_keeps_unpurged_fields_verbatim(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the purge comparison is case-insensitive; forwarded names are not rewritten."""
    windy, session = _make_windy(monkeypatch)

    await windy.push_data_to_windy({"UV": "3", "TempF": "70.1"})

    params = session.calls[0]["params"]
    assert params["UV"] == "3"
    assert params["TempF"] == "70.1"


@pytest.mark.asyncio
async def test_windy_does_not_mutate_the_station_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    """The handler reuses the payload for Pocasi Meteo and the sensors afterwards."""
    windy, _session = _make_windy(monkeypatch)
    payload = {"ID": "ha-id", "PASSWORD": "ha-secret", "solarRadiation": "512.4", "tempf": "70.1"}
    original = dict(payload)

    await windy.push_data_to_windy(payload)

    assert payload == original


@pytest.mark.asyncio
async def test_windy_wslink_conversion_still_applies_after_purge(monkeypatch: pytest.MonkeyPatch) -> None:
    windy, session = _make_windy(monkeypatch)

    await windy.push_data_to_windy(
        {"wsid": "ha-id", "WSPW": "ha-secret", "t1tem": "11.3", "t1hum": "92", "t1uvi": "2", "rbar": "1013.3"},
        wslink=True,
    )

    assert session.calls[0]["params"] == {
        "temp": "11.3",
        "humidity": "92",
        "uv": "2",
        "mbar": "1013.3",
        "id": "windy-station",
        "time": "now",
    }


@pytest.mark.asyncio
async def test_windy_respects_send_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guard for the helper above: nothing is sent before the next window opens."""
    windy, session = _make_windy(monkeypatch)
    windy.next_update = datetime.now() + timedelta(minutes=5)

    assert await windy.push_data_to_windy({"tempf": "70.1"}) is False
    assert session.calls == []


# ---------------------------------------------------------------------------
# Webhook handler, end to end
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _RequestStub:
    """Minimal aiohttp Request stub: the handler reads `.query` and awaits `.post()`."""

    query: dict[str, Any]
    post_data: dict[str, Any] | None = None

    async def post(self) -> dict[str, Any]:
        return self.post_data or {}


def _make_entry(*, loaded: list[str] | None = None, windy_enabled: bool = False) -> Any:
    """Create a config entry stub for the PWS / WU protocol."""
    return SimpleNamespace(
        entry_id="test_entry_id",
        # DataUpdateCoordinator registers its shutdown with the entry it is bound to.
        async_on_unload=lambda *_args, **_kwargs: None,
        options={
            WSLINK: False,
            API_ID: "ha-id",
            API_KEY: "ha-secret",
            WINDY_ENABLED: windy_enabled,
            POCASI_CZ_ENABLED: False,
            SENSORS_TO_LOAD: loaded or [],
            WINDY_LOGGER_ENABLED: False,
            WINDY_STATION_ID: "windy-station",
            WINDY_STATION_PW: "windy-password",
        },
    )


def _make_coordinator(hass: HomeAssistant, entry: Any) -> WeatherDataUpdateCoordinator:
    """Create the coordinator the way Home Assistant does during entry setup.

    The coordinator does not pass its config entry on to `DataUpdateCoordinator`, which
    then takes it from the `current_entry` context Home Assistant sets while it runs
    `async_setup_entry`. Outside that context the entry would be reset to None.
    """
    token = current_entry.set(entry)
    try:
        return WeatherDataUpdateCoordinator(hass, entry)
    finally:
        current_entry.reset(token)


@pytest.fixture
def handler_mocks(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Stub the side effects of discovering a new sensor (translations, options)."""
    mocks = SimpleNamespace(
        update_options=AsyncMock(return_value=True),
        translated_notification=AsyncMock(),
        translations=AsyncMock(side_effect=lambda _hass, _domain, translation_key, **_kwargs: translation_key),
    )
    for name in ("update_options", "translated_notification", "translations"):
        monkeypatch.setattr(f"custom_components.sws12500.{name}", getattr(mocks, name))
    return mocks


@pytest.mark.asyncio
async def test_handler_creates_uv_and_solar_sensors_from_vevor_payload(hass, handler_mocks) -> None:
    """The reported bug: `uv` / `solarRadiation` were dropped and the sensors never appeared."""
    coordinator = _make_coordinator(hass, _make_entry())
    request = _RequestStub(query={"ID": "ha-id", "PASSWORD": "ha-secret", **VEVOR_PAYLOAD})

    response = await coordinator.recieved_data(request)  # type: ignore[arg-type]

    assert response.status == 200
    assert coordinator.data[UV] == "3"
    assert coordinator.data[SOLAR_RADIATION] == "512.4"
    assert coordinator.data[OUTSIDE_TEMP] == "70.1"

    # Both sensors are queued for loading, which is what creates the entities.
    handler_mocks.update_options.assert_awaited_once()
    _hass, _entry, option_key, discovered = handler_mocks.update_options.await_args.args
    assert option_key == SENSORS_TO_LOAD
    assert {UV, SOLAR_RADIATION} <= set(discovered)


@pytest.mark.asyncio
@pytest.mark.parametrize(("uv_field", "solar_field"), [("UV", "solarradiation"), ("uv", "solarRadiation")])
async def test_handler_yields_same_data_for_both_spellings(
    hass, handler_mocks, uv_field: str, solar_field: str
) -> None:
    """The legacy spelling and the newly reported one end up in the same sensors."""
    coordinator = _make_coordinator(hass, _make_entry())
    request = _RequestStub(query={"ID": "ha-id", "PASSWORD": "ha-secret", uv_field: "3", solar_field: "512.4"})

    await coordinator.recieved_data(request)  # type: ignore[arg-type]

    assert coordinator.data == {UV: "3", SOLAR_RADIATION: "512.4"}


@pytest.mark.asyncio
async def test_handler_reads_fields_from_post_body_as_well(hass, handler_mocks) -> None:
    coordinator = _make_coordinator(hass, _make_entry())
    request = _RequestStub(
        query={"ID": "ha-id", "PASSWORD": "ha-secret"},
        post_data={"uv": "4", "solarRadiation": "300"},
    )

    await coordinator.recieved_data(request)  # type: ignore[arg-type]

    assert coordinator.data == {UV: "4", SOLAR_RADIATION: "300"}


@pytest.mark.asyncio
async def test_handler_does_not_rediscover_already_loaded_sensors(hass, handler_mocks) -> None:
    coordinator = _make_coordinator(hass, _make_entry(loaded=[UV, SOLAR_RADIATION]))
    request = _RequestStub(query={"ID": "ha-id", "PASSWORD": "ha-secret", "uv": "3", "solarRadiation": "512.4"})

    await coordinator.recieved_data(request)  # type: ignore[arg-type]

    assert coordinator.data == {UV: "3", SOLAR_RADIATION: "512.4"}
    handler_mocks.update_options.assert_not_awaited()
    handler_mocks.translated_notification.assert_not_awaited()


@pytest.mark.asyncio
async def test_handler_forwards_purged_payload_to_windy(hass, handler_mocks, monkeypatch: pytest.MonkeyPatch) -> None:
    """End to end through the handler: station credentials and `solarRadiation` stay home."""
    session = _WindySession()
    monkeypatch.setattr(
        "custom_components.sws12500.windy_func.async_get_clientsession",
        lambda *_args, **_kwargs: session,
    )
    coordinator = _make_coordinator(hass, _make_entry(windy_enabled=True))
    coordinator.windy.next_update = datetime.now() - timedelta(seconds=1)
    request = _RequestStub(
        query={"ID": "ha-id", "PASSWORD": "ha-secret", "uv": "3", "solarRadiation": "512.4", "tempf": "70.1"}
    )

    await coordinator.recieved_data(request)  # type: ignore[arg-type]

    assert session.calls[0]["params"] == {"uv": "3", "tempf": "70.1", "id": "windy-station", "time": "now"}
    # Forwarding must not eat the readings the sensors need.
    assert coordinator.data == {UV: "3", SOLAR_RADIATION: "512.4", OUTSIDE_TEMP: "70.1"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "credentials",
    [
        {"id": "ha-id", "password": "ha-secret"},
        {"Id": "ha-id", "Password": "ha-secret"},
        {"ID": "ha-id", "password": "ha-secret"},
    ],
)
async def test_handler_still_requires_exact_credential_field_names(hass, handler_mocks, credentials) -> None:
    """Case-insensitivity covers readings only; the credential parameters are unchanged."""
    coordinator = _make_coordinator(hass, _make_entry())
    request = _RequestStub(query={**credentials, "uv": "3"})

    with pytest.raises(HTTPUnauthorized):
        await coordinator.recieved_data(request)  # type: ignore[arg-type]

    assert coordinator.data is None
