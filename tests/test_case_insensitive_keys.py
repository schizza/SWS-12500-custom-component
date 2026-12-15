"""Tests for case-insensitive matching of station field names.

Stations disagree on the spelling of the same field: a VEVOR YT60233 sends ``uv`` and
``solarRadiation``, a Sencor SWS 12500 switched from ``UV`` to ``uv`` with a firmware
update. The webhook handler normalizes the field names once at ingress, so every lookup
that follows is indifferent to that. Covers:

- the lookup tables hold lower-case keys only
- ``utils.normalize_keys`` and the remap helpers fed with its output
- ``utils.anonymize`` masks credentials in any spelling
- the webhook handler end to end, for both the PWS / WU and the WSLink protocol
- Windy and Pocasi Meteo forwarding never pass the station's own credentials on
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from aiohttp.web_exceptions import HTTPUnauthorized
import pytest

from custom_components.sws12500.const import (
    API_ID,
    API_KEY,
    DEFAULT_URL,
    OUTSIDE_HUMIDITY,
    OUTSIDE_TEMP,
    POCASI_CZ_API_ID,
    POCASI_CZ_API_KEY,
    POCASI_CZ_ENABLED,
    POCASI_CZ_LOGGER_ENABLED,
    POCASI_CZ_SEND_INTERVAL,
    POCASI_CZ_URL,
    PURGE_DATA,
    REMAP_ITEMS,
    REMAP_WSLINK_ITEMS,
    SENSORS_TO_LOAD,
    SOLAR_RADIATION,
    UV,
    WINDY_ENABLED,
    WINDY_LOGGER_ENABLED,
    WINDY_STATION_ID,
    WINDY_STATION_PW,
    WSLINK,
    WSLINK_URL,
)
from custom_components.sws12500.coordinator import WeatherDataUpdateCoordinator
from custom_components.sws12500.pocasti_cz import PocasiPush
from custom_components.sws12500.utils import (
    SECRET_FIELDS,
    anonymize,
    normalize_keys,
    remap_items,
    remap_wslink_items,
)
from custom_components.sws12500.windy_func import WindyPush
from homeassistant.util import dt as dt_util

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
    [
        ("REMAP_ITEMS", REMAP_ITEMS),
        ("REMAP_WSLINK_ITEMS", REMAP_WSLINK_ITEMS),
        ("PURGE_DATA", PURGE_DATA),
        ("SECRET_FIELDS", SECRET_FIELDS),
    ],
)
def test_lookup_tables_hold_lowercase_keys_only(name: str, table) -> None:
    """A key with an upper-case letter could never match a normalized field name."""
    offending = [key for key in table if key != key.lower()]

    assert not offending, f"{name} must be lower-case only, found {offending}"


def test_remap_items_table_has_one_entry_per_field() -> None:
    """Extra spellings are covered by the normalization, not by more entries."""
    assert "UV" not in REMAP_ITEMS
    assert "solarRadiation" not in REMAP_ITEMS
    assert REMAP_ITEMS["uv"] == UV
    assert REMAP_ITEMS["solarradiation"] == SOLAR_RADIATION


def test_purge_data_covers_every_credential_a_station_sends() -> None:
    """Station credentials must never be forwarded to Windy, whatever their spelling."""
    assert {"id", "password", "wsid", "wspw", "passkey"} <= PURGE_DATA


# ---------------------------------------------------------------------------
# normalize_keys
# ---------------------------------------------------------------------------


def test_normalize_keys_lowercases_names_and_keeps_values() -> None:
    assert normalize_keys({"UV": "MiXeD", "solarRadiation": 512.4, "tempf": None}) == {
        "uv": "MiXeD",
        "solarradiation": 512.4,
        "tempf": None,
    }


def test_normalize_keys_returns_a_new_dict() -> None:
    """The verbatim payload is still needed afterwards for Pocasi Meteo and the dev log."""
    payload = {"UV": "3"}

    normalized = normalize_keys(payload)

    assert payload == {"UV": "3"}
    assert normalized is not payload


def test_normalize_keys_last_spelling_wins_when_field_is_sent_twice() -> None:
    assert normalize_keys({"UV": "1", "uv": "2"}) == {"uv": "2"}
    assert normalize_keys({"uv": "2", "UV": "1"}) == {"uv": "1"}


def test_normalize_keys_handles_empty_payload() -> None:
    assert normalize_keys({}) == {}


# ---------------------------------------------------------------------------
# Remap helpers fed with a normalized payload
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["uv", "UV", "Uv", "uV"])
def test_remap_items_maps_uv_in_any_spelling(field: str) -> None:
    assert remap_items(normalize_keys({field: "3"})) == {UV: "3"}


@pytest.mark.parametrize("field", ["solarradiation", "solarRadiation", "SolarRadiation", "SOLARRADIATION"])
def test_remap_items_maps_solar_radiation_in_any_spelling(field: str) -> None:
    assert remap_items(normalize_keys({field: "512.4"})) == {SOLAR_RADIATION: "512.4"}


@pytest.mark.parametrize("field", sorted(REMAP_ITEMS))
def test_remap_items_maps_every_known_field_in_upper_case(field: str) -> None:
    """The rule applies to the whole table, not just the two reported fields."""
    assert remap_items(normalize_keys({field.upper(): "1"})) == {REMAP_ITEMS[field]: "1"}


@pytest.mark.parametrize("field", sorted(REMAP_ITEMS))
def test_remap_items_keeps_mapping_lowercase_fields(field: str) -> None:
    """Stations that already worked keep working."""
    assert remap_items(normalize_keys({field: "1"})) == {REMAP_ITEMS[field]: "1"}


def test_remap_items_maps_the_reported_vevor_payload() -> None:
    remapped = remap_items(normalize_keys(VEVOR_PAYLOAD))

    assert remapped[UV] == "3"
    assert remapped[SOLAR_RADIATION] == "512.4"
    assert remapped[OUTSIDE_TEMP] == "70.1"
    assert remapped[OUTSIDE_HUMIDITY] == "55"
    # `dateutc` is not a sensor and must not leak into the coordinator data.
    assert set(remapped) <= set(REMAP_ITEMS.values())


def test_remap_items_drops_unknown_fields_and_credentials() -> None:
    payload = normalize_keys({"ID": "station", "PASSWORD": "secret", "Foo": "1", "tempf": "70"})

    assert remap_items(payload) == {OUTSIDE_TEMP: "70"}


@pytest.mark.parametrize("field", sorted(REMAP_WSLINK_ITEMS))
def test_remap_wslink_items_maps_every_known_field_in_upper_case(field: str) -> None:
    """WSLink goes through the same normalization as the PWS / WU protocol."""
    assert remap_wslink_items(normalize_keys({field.upper(): "1"})) == {REMAP_WSLINK_ITEMS[field]: "1"}


def test_remap_wslink_connection_gate_is_case_insensitive() -> None:
    """A `T1CN=0` flag must drop the outdoor readings just like `t1cn=0` does."""
    connected = remap_wslink_items(normalize_keys({"T1CN": "1", "T1TEM": "11.3"}))
    disconnected = remap_wslink_items(normalize_keys({"T1CN": "0", "T1TEM": "11.3"}))

    assert connected[OUTSIDE_TEMP] == "11.3"
    assert OUTSIDE_TEMP not in disconnected


# ---------------------------------------------------------------------------
# anonymize
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field",
    [
        "ID",
        "id",
        "Id",
        "PASSWORD",
        "password",
        "Password",
        "wsid",
        "WSID",
        "wspw",
        "WsPw",
        "passkey",
        "PASSKEY",
        "PAS",
        "pas",
    ],
)
def test_anonymize_masks_credentials_in_any_spelling(field: str) -> None:
    """A credential that authenticates in lower case must not reach the dev log either."""
    assert anonymize({field: "secret", "tempf": "70"}) == {field: "***", "tempf": "70"}


def test_anonymize_keeps_field_names_and_readings_untouched() -> None:
    assert anonymize({"UV": "3", "solarRadiation": "512.4"}) == {"UV": "3", "solarRadiation": "512.4"}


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


def _make_entry(
    *,
    wslink: bool = False,
    loaded: list[str] | None = None,
    windy_enabled: bool = False,
    pocasi_enabled: bool = False,
    dev_debug: bool = False,
) -> Any:
    """Create a config entry stub; `loaded` sensors are not rediscovered."""
    entry = SimpleNamespace()
    entry.entry_id = "test_entry_id"
    entry.options = {
        WSLINK: wslink,
        API_ID: "ha-id",
        API_KEY: "ha-secret",
        WINDY_ENABLED: windy_enabled,
        POCASI_CZ_ENABLED: pocasi_enabled,
        SENSORS_TO_LOAD: loaded or [],
        "dev_debug_checkbox": dev_debug,
    }
    entry.async_on_unload = lambda *_args, **_kwargs: None
    entry.runtime_data = SimpleNamespace(
        health_coordinator=None,
        add_sensor_entities=None,
        add_binary_entities=None,
        last_seen={},
        started_at=dt_util.utcnow(),
    )
    return entry


def _coordinator(hass, payload_fields: dict[str, Any], **entry_kwargs: Any) -> WeatherDataUpdateCoordinator:
    """Return a coordinator whose entry already knows the sensors this payload yields.

    Discovery of new sensors has its own tests; preloading keeps these focused on what
    the handler reads from the request.
    """
    normalized = normalize_keys(payload_fields)
    remap = remap_wslink_items if entry_kwargs.get("wslink") else remap_items
    return WeatherDataUpdateCoordinator(hass, _make_entry(loaded=list(remap(normalized)), **entry_kwargs))


@pytest.mark.asyncio
async def test_handler_reads_uv_and_solar_radiation_from_vevor_payload(hass) -> None:
    """The reported bug: `uv` / `solarRadiation` were dropped and the sensors stayed unknown."""
    coordinator = _coordinator(hass, VEVOR_PAYLOAD)
    request = _RequestStub(query={"ID": "ha-id", "PASSWORD": "ha-secret", **VEVOR_PAYLOAD})

    response = await coordinator.received_data(request)  # type: ignore[arg-type]

    assert response.status == 200
    assert coordinator.data[UV] == "3"
    assert coordinator.data[SOLAR_RADIATION] == "512.4"
    assert coordinator.data[OUTSIDE_TEMP] == "70.1"


@pytest.mark.asyncio
async def test_handler_discovers_uv_and_solar_sensors(hass, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fields in a new spelling are queued for loading, which is what creates the entities."""
    update_options = AsyncMock(return_value=True)
    monkeypatch.setattr("custom_components.sws12500.coordinator.update_options", update_options)
    monkeypatch.setattr("custom_components.sws12500.coordinator.translations", AsyncMock(return_value="name"))
    monkeypatch.setattr("custom_components.sws12500.coordinator.translated_notification", AsyncMock())
    monkeypatch.setattr("custom_components.sws12500.coordinator.add_new_sensors", MagicMock())
    monkeypatch.setattr("custom_components.sws12500.coordinator.add_new_binary_sensors", MagicMock())
    coordinator = WeatherDataUpdateCoordinator(hass, _make_entry())
    request = _RequestStub(query={"ID": "ha-id", "PASSWORD": "ha-secret", "uv": "3", "solarRadiation": "512.4"})

    await coordinator.received_data(request)  # type: ignore[arg-type]

    update_options.assert_awaited_once()
    _hass, _entry, option_key, discovered = update_options.await_args.args
    assert option_key == SENSORS_TO_LOAD
    assert set(discovered) == {UV, SOLAR_RADIATION}


@pytest.mark.asyncio
@pytest.mark.parametrize(("uv_field", "solar_field"), [("UV", "solarradiation"), ("uv", "solarRadiation")])
async def test_handler_yields_same_data_for_both_spellings(hass, uv_field: str, solar_field: str) -> None:
    """The legacy spelling and the newly reported one end up in the same sensors."""
    fields = {uv_field: "3", solar_field: "512.4"}
    coordinator = _coordinator(hass, fields)
    request = _RequestStub(query={"ID": "ha-id", "PASSWORD": "ha-secret", **fields})

    await coordinator.received_data(request)  # type: ignore[arg-type]

    assert coordinator.data == {UV: "3", SOLAR_RADIATION: "512.4"}


@pytest.mark.asyncio
async def test_handler_reads_fields_from_post_body_as_well(hass) -> None:
    fields = {"uv": "4", "solarRadiation": "300"}
    coordinator = _coordinator(hass, fields)
    request = _RequestStub(query={"ID": "ha-id", "PASSWORD": "ha-secret"}, post_data=fields)

    await coordinator.received_data(request)  # type: ignore[arg-type]

    assert coordinator.data == {UV: "4", SOLAR_RADIATION: "300"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "credentials",
    [
        {"ID": "ha-id", "PASSWORD": "ha-secret"},
        {"id": "ha-id", "password": "ha-secret"},
        {"Id": "ha-id", "Password": "ha-secret"},
        {"ID": "ha-id", "password": "ha-secret"},
    ],
)
async def test_handler_accepts_credential_parameters_in_any_spelling(hass, credentials) -> None:
    """The parameter *names* are case-insensitive like every other field."""
    coordinator = _coordinator(hass, {"tempf": "70.1"})
    request = _RequestStub(query={**credentials, "tempf": "70.1"})

    response = await coordinator.received_data(request)  # type: ignore[arg-type]

    assert response.status == 200
    assert coordinator.data == {OUTSIDE_TEMP: "70.1"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "credentials",
    [
        {"id": "HA-ID", "password": "ha-secret"},
        {"id": "ha-id", "password": "HA-SECRET"},
        {"id": "ha-id", "password": "wrong"},
        {"id": "ha-id"},
        {"password": "ha-secret"},
    ],
)
async def test_handler_still_compares_credential_values_exactly(hass, credentials) -> None:
    """Only the names are relaxed - a value in the wrong case is a wrong value."""
    coordinator = _coordinator(hass, {"tempf": "70.1"})
    request = _RequestStub(query={**credentials, "tempf": "70.1"})

    with pytest.raises(HTTPUnauthorized):
        await coordinator.received_data(request)  # type: ignore[arg-type]

    assert coordinator.data is None


@pytest.mark.asyncio
async def test_handler_normalizes_wslink_payload(hass) -> None:
    fields = {"T1CN": "1", "T1TEM": "11.3", "T1Hum": "92"}
    coordinator = _coordinator(hass, fields, wslink=True)
    request = _RequestStub(query={"WSID": "ha-id", "WsPw": "ha-secret", **fields})

    response = await coordinator.received_data(request)  # type: ignore[arg-type]

    assert response.status == 200
    assert coordinator.data[OUTSIDE_TEMP] == "11.3"
    assert coordinator.data[OUTSIDE_HUMIDITY] == "92"


@pytest.mark.asyncio
async def test_handler_hands_normalized_payload_to_windy_and_verbatim_to_pocasi(hass) -> None:
    """Windy speaks lower-case; Pocasi Meteo gets what the station actually sent."""
    fields = {"UV": "3", "solarRadiation": "512.4", "tempf": "70.1"}
    coordinator = _coordinator(hass, fields, windy_enabled=True, pocasi_enabled=True)
    coordinator.windy.push_data_to_windy = AsyncMock(return_value=True)  # type: ignore[method-assign]
    coordinator.pocasi.push_data_to_server = AsyncMock()  # type: ignore[method-assign]
    sent = {"ID": "ha-id", "PASSWORD": "ha-secret", **fields}

    await coordinator.received_data(_RequestStub(query=sent))  # type: ignore[arg-type]

    coordinator.windy.push_data_to_windy.assert_awaited_once_with(normalize_keys(sent), "pws")
    coordinator.pocasi.push_data_to_server.assert_awaited_once_with(sent, "WU")


@pytest.mark.asyncio
async def test_handler_dev_log_masks_lowercase_credentials(hass, caplog: pytest.LogCaptureFixture) -> None:
    """Lower-case credentials now authenticate, so they must be masked in the dev log too."""
    coordinator = _coordinator(hass, {"tempf": "70.1"}, dev_debug=True)
    request = _RequestStub(query={"id": "ha-id", "password": "ha-secret", "tempf": "70.1"})

    with caplog.at_level("INFO"):
        await coordinator.received_data(request)  # type: ignore[arg-type]

    dev_log = [record.getMessage() for record in caplog.records if record.getMessage().startswith("Dev log:")]
    assert len(dev_log) == 1
    assert "ha-secret" not in dev_log[0]
    assert "ha-id" not in dev_log[0]
    assert "70.1" in dev_log[0]


# ---------------------------------------------------------------------------
# Forwarders
# ---------------------------------------------------------------------------


class _Response:
    """Stand-in for the aiohttp response context manager."""

    status = 200

    async def text(self) -> str:
        return "OK"

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _Session:
    """Records the requests a forwarder performs."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> _Response:
        self.calls.append({"method": "GET", "url": url, **kwargs})
        return _Response()

    def post(self, url: str, **kwargs: Any) -> _Response:
        self.calls.append({"method": "POST", "url": url, **kwargs})
        return _Response()


def _make_windy(monkeypatch: pytest.MonkeyPatch) -> tuple[WindyPush, _Session]:
    """Return a WindyPush that is due to send, wired to a recording session."""
    entry = SimpleNamespace(
        entry_id="test_entry_id",
        options={
            WINDY_ENABLED: True,
            WINDY_LOGGER_ENABLED: False,
            WINDY_STATION_ID: "windy-station",
            WINDY_STATION_PW: "windy-password",
        },
    )
    session = _Session()
    monkeypatch.setattr("custom_components.sws12500.windy_func.async_get_clientsession", lambda _hass: session)

    windy = WindyPush(SimpleNamespace(), entry)  # type: ignore[arg-type]
    windy.next_update = dt_util.utcnow() - timedelta(seconds=1)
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
        "wsid",
        "WSID",
        "wspw",
        "WSPW",
        "passkey",
        "PASSKEY",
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
    ],
)
async def test_windy_purges_field_in_any_spelling(monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    """The purge holds for any caller, not only for an already normalized payload."""
    windy, session = _make_windy(monkeypatch)

    assert await windy.push_data_to_windy({field: "station-value", "tempf": "70.1"}, "pws") is True

    # `id` is the one purged name Windy needs back - but as *our* station id.
    assert session.calls[0]["params"] == {"tempf": "70.1", "id": "windy-station", "time": "now"}


@pytest.mark.asyncio
async def test_windy_forwards_the_reported_vevor_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    windy, session = _make_windy(monkeypatch)
    payload = normalize_keys({"ID": "ha-id", "PASSWORD": "ha-secret", **VEVOR_PAYLOAD})

    await windy.push_data_to_windy(payload, "pws")

    call = session.calls[0]
    assert call["params"] == {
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
    assert call["headers"] == {"Authorization": "Bearer windy-password"}


@pytest.fixture
def pocasi(monkeypatch: pytest.MonkeyPatch) -> tuple[PocasiPush, _Session]:
    """A PocasiPush that is due to send, wired to a recording session."""
    entry = SimpleNamespace(
        entry_id="test_entry_id",
        options={
            POCASI_CZ_API_ID: "pocasi-id",
            POCASI_CZ_API_KEY: "pocasi-key",
            POCASI_CZ_ENABLED: True,
            POCASI_CZ_LOGGER_ENABLED: False,
            POCASI_CZ_SEND_INTERVAL: 30,
        },
    )
    session = _Session()
    monkeypatch.setattr("custom_components.sws12500.pocasti_cz.async_get_clientsession", lambda _hass: session)

    pusher = PocasiPush(SimpleNamespace(), entry)  # type: ignore[arg-type]
    pusher.next_update = dt_util.utcnow() - timedelta(seconds=1)
    return pusher, session


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "station_credentials",
    [
        {"ID": "ha-id", "PASSWORD": "ha-secret"},
        {"id": "ha-id", "password": "ha-secret"},
        {"Id": "ha-id", "Password": "ha-secret"},
        {"ID": "ha-id", "PASSWORD": "ha-secret", "id": "ha-id", "password": "ha-secret"},
    ],
)
async def test_pocasi_wu_replaces_station_credentials_in_any_spelling(pocasi, station_credentials) -> None:
    """The station's pair authenticates against Home Assistant and must stay home."""
    pusher, session = pocasi

    await pusher.push_data_to_server({**station_credentials, "UV": "3", "tempf": "70.1"}, "WU")

    call = session.calls[0]
    assert call["url"] == f"{POCASI_CZ_URL}{DEFAULT_URL}"
    assert call["params"] == {"UV": "3", "tempf": "70.1", "ID": "pocasi-id", "PASSWORD": "pocasi-key"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "station_credentials",
    [
        {"wsid": "ha-id", "wspw": "ha-secret"},
        {"WSID": "ha-id", "WSPW": "ha-secret"},
        {"WsId": "ha-id", "WsPw": "ha-secret"},
    ],
)
async def test_pocasi_wslink_replaces_station_credentials_in_any_spelling(pocasi, station_credentials) -> None:
    pusher, session = pocasi

    await pusher.push_data_to_server({**station_credentials, "t1tem": "11.3"}, "WSLINK")

    call = session.calls[0]
    assert call["url"] == f"{POCASI_CZ_URL}{WSLINK_URL}"
    assert call["params"] == {"t1tem": "11.3", "wsid": "pocasi-id", "wspw": "pocasi-key"}


@pytest.mark.asyncio
async def test_pocasi_forwards_readings_verbatim(pocasi) -> None:
    """Field names are not rewritten: their server may depend on the WU spelling."""
    pusher, session = pocasi

    await pusher.push_data_to_server({"ID": "ha-id", "PASSWORD": "ha-secret", **VEVOR_PAYLOAD, "UV": "5"}, "WU")

    params = session.calls[0]["params"]
    assert params["solarRadiation"] == "512.4"
    assert params["uv"] == "3"
    assert params["UV"] == "5"


@pytest.mark.asyncio
async def test_pocasi_ecowitt_payload_is_untouched(pocasi) -> None:
    """The credential stripping is for WU / WSLink only - Ecowitt is forwarded verbatim."""
    pusher, session = pocasi
    payload = {"PASSKEY": "station-passkey", "tempf": "70.1", "ID": "not-a-credential-here"}

    await pusher.push_data_to_server(payload, "ECOWITT")

    call = session.calls[0]
    assert call["method"] == "POST"
    assert call["data"] == payload


@pytest.mark.asyncio
async def test_pocasi_does_not_mutate_the_station_payload(pocasi) -> None:
    pusher, _session = pocasi
    payload = {"id": "ha-id", "password": "ha-secret", "tempf": "70.1"}
    original = dict(payload)

    await pusher.push_data_to_server(payload, "WU")

    assert payload == original
