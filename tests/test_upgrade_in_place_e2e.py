"""End-to-end proof that updating the integration in place breaks nothing a user relies on.

The scenario is the one every existing user goes through: the previous version ran,
created its entities and recorded measurements, then the files were replaced by HACS
and Home Assistant restarted. Nothing is reconfigured. After that:

- the config entry is migrated and set up,
- every entity keeps its `entity_id` (and with it its history),
- the station's next upload lands in those same entities,
- forwarding and the protocol the user had enabled keep working.

The stored options are written as literals, exactly as the released versions wrote
them, on purpose: importing today's constants would make the test follow a rename
instead of catching it.

Three installs are covered: 1.8.x with the PWS / WU protocol, 1.8.x with WSLink, and
2.0.0pre1 with an Ecowitt station. The first two are hands-off; the third needs one
choice from the user, and its test pins down exactly what happens until they make it.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from custom_components.sws12500.const import DOMAIN
from homeassistant.components.recorder.history import get_significant_states
from homeassistant.components.recorder.util import get_instance
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_RESTORED, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er, issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

STATION_ID = "upgrade-station"
STATION_PW = "upgrade-secret"
WEBHOOK_ID = "0123456789abcdef0123456789abcdef"

PWS_URL = "/weatherstation/updateweatherstation.php"
WSLINK_URL = "/data/upload.php"
ECOWITT_URL = f"/weatherhub/{WEBHOOK_ID}"

# Options exactly as 1.8.x stored them (config entry version 1). Note the misspelled
# Pocasi Meteo flag - that is what is on disk in every existing install.
OPTIONS_1_8_COMMON: dict[str, Any] = {
    "API_ID": STATION_ID,
    "API_KEY": STATION_PW,
    "dev_debug_checkbox": False,
    "WINDY_STATION_ID": "",
    "WINDY_STATION_PWD": "",
    "windy_enabled_checkbox": False,
    "windy_logger_checkbox": False,
    "POCASI_CZ_API_ID": "pocasi-id",
    "POCASI_CZ_API_KEY": "pocasi-key",
    "POCASI_SEND_INTERVAL": 30,
    "pocasi_enabled_chcekbox": True,
    "pocasi_logger_checkbox": False,
}


@pytest.fixture(autouse=True)
def _recorder(recorder_mock) -> None:
    """History is what an upgrade must not cost, so every test runs a real recorder."""


@pytest.fixture(autouse=True)
def pocasi_forward(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Record Pocasi Meteo forwarding instead of reaching out to the real service."""
    forward = AsyncMock()
    monkeypatch.setattr("custom_components.sws12500.pocasti_cz.PocasiPush.push_data_to_server", forward)
    return forward


def _previous_install(
    hass: HomeAssistant,
    *,
    options: dict[str, Any],
    sensors: dict[str, str],
    binary_sensors: dict[str, str] | None = None,
) -> tuple[MockConfigEntry, dict[str, str], str]:
    """Create what a previous version left on disk: entry, device and entities.

    `sensors` / `binary_sensors` map unique_id -> object_id. Returns the entry, a
    unique_id -> entity_id map and the device id.
    """
    entry = MockConfigEntry(domain=DOMAIN, title=DOMAIN, version=1, data=dict(options), options=dict(options))
    entry.add_to_hass(hass)

    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN,)},  # type: ignore[arg-type]
        name="Weather Station SWS 12500",
        manufacturer="Schizza",
        model="Weather Station SWS 12500",
        entry_type=dr.DeviceEntryType.SERVICE,
    )

    registry = er.async_get(hass)
    entity_ids: dict[str, str] = {}
    for platform, wanted in (("sensor", sensors), ("binary_sensor", binary_sensors or {})):
        for unique_id, object_id in wanted.items():
            registered = registry.async_get_or_create(
                platform,
                DOMAIN,
                unique_id,
                config_entry=entry,
                device_id=device.id,
                suggested_object_id=object_id,
            )
            assert registered.entity_id == f"{platform}.{object_id}"
            entity_ids[unique_id] = registered.entity_id

    return entry, entity_ids, device.id


async def _record_and_restart(hass: HomeAssistant, entity_id: str, readings: tuple[str, ...]) -> None:
    """Record measurements under the previous version, then simulate the restart."""
    attributes = {"unit_of_measurement": "°C", "device_class": "temperature", "state_class": "measurement"}
    for reading in readings:
        hass.states.async_set(entity_id, reading, attributes)
        await hass.async_block_till_done()
    await async_wait_recording_done(hass)

    # After a restart a registered entity nothing drives yet sits at this placeholder.
    hass.states.async_set(entity_id, STATE_UNAVAILABLE, {**attributes, ATTR_RESTORED: True})
    await hass.async_block_till_done()


async def _history(hass: HomeAssistant, entity_id: str, since) -> list[str]:
    """Read back the recorded states the History panel would draw."""
    states = await get_instance(hass).async_add_executor_job(get_significant_states, hass, since, None, [entity_id])
    return [state.state for state in states.get(entity_id, [])]


def _assert_entities_kept(hass: HomeAssistant, entry: MockConfigEntry, entity_ids: dict[str, str], device_id: str) -> None:
    """Every entity of the previous version is still the same registry row."""
    registry = er.async_get(hass)
    ours = er.async_entries_for_config_entry(registry, entry.entry_id)

    for unique_id, entity_id in entity_ids.items():
        platform = entity_id.split(".", 1)[0]
        assert registry.async_get_entity_id(platform, DOMAIN, unique_id) == entity_id, (
            f"{unique_id} moved away from {entity_id} - its history would be orphaned"
        )

    duplicated = [entity.entity_id for entity in ours if entity.entity_id.rsplit("_", 1)[-1].isdigit()]
    assert not duplicated, f"entities were recreated next to the existing ones: {duplicated}"

    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert [device.id for device in devices] == [device_id], "the station device must stay the one it was"


def _our_issues(hass: HomeAssistant) -> set[str]:
    """Return the translation keys of the Repairs issues this integration raised."""
    return {
        issue.translation_key or issue_id
        for (domain, issue_id), issue in ir.async_get(hass).issues.items()
        if domain == DOMAIN
    }


# ---------------------------------------------------------------------------
# 1.8.x, PWS / WU protocol
# ---------------------------------------------------------------------------


async def test_upgrade_from_1_8_pws_keeps_entities_history_and_data_flow(
    hass: HomeAssistant,
    enable_custom_integrations,
    hass_client_no_auth,
    pocasi_forward: AsyncMock,
) -> None:
    assert await async_setup_component(hass, "http", {"http": {}})
    since = dt_util.utcnow() - timedelta(hours=1)

    sensors = {
        "outside_temp": "weather_station_sws_12500_outside_temperature",
        "outside_humidity": "weather_station_sws_12500_outside_humidity",
        "baro_pressure": "weather_station_sws_12500_barometric_pressure",
        "wind_dir": "weather_station_sws_12500_wind_direction",
        "wind_azimut": "weather_station_sws_12500_bearing",
        "rain": "weather_station_sws_12500_rain",
        "daily_rain": "weather_station_sws_12500_daily_precipitation",
        "solar_radiation": "weather_station_sws_12500_solar_irradiance",
        # Renamed by the user - the name must survive just like the generated ones.
        "uv": "zahrada_uv_index",
    }
    entry, entity_ids, device_id = _previous_install(
        hass,
        options={**OPTIONS_1_8_COMMON, "wslink": False, "sensors_to_load": list(sensors)},
        sensors=sensors,
    )
    temperature = entity_ids["outside_temp"]
    await _record_and_restart(hass, temperature, ("18.6", "19.4", "20.2"))

    # The update: new files, restart, nothing typed in.
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.version == 2
    _assert_entities_kept(hass, entry, entity_ids, device_id)

    # The station keeps uploading exactly as before.
    client = await hass_client_no_auth()
    response = await client.get(
        PWS_URL,
        params={
            "ID": STATION_ID,
            "PASSWORD": STATION_PW,
            "action": "updateraw",
            "dateutc": "now",
            "tempf": "70.1",
            "humidity": "55",
            "baromin": "29.92",
            "winddir": "180",
            "rainin": "0.1",
            "dailyrainin": "0.2",
            "solarradiation": "512.4",
            "UV": "3",
        },
    )
    assert response.status == 200
    assert await response.text() == "OK"
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)

    # The readings land in the entities the user already has on dashboards.
    assert float(hass.states.get(temperature).state) == pytest.approx(21.17, abs=0.05)
    assert hass.states.get(entity_ids["outside_humidity"]).state == "55"
    # 1.8.x passed the UV index through as the text the station sent ("3"); it is a
    # number now, so the state reads "3.0". Same value, same entity.
    assert float(hass.states.get(entity_ids["uv"]).state) == 3.0
    assert float(hass.states.get(entity_ids["solar_radiation"]).state) == pytest.approx(512.4)
    assert hass.states.get(entity_ids["wind_azimut"]).state not in (STATE_UNAVAILABLE, "unknown")
    _assert_entities_kept(hass, entry, entity_ids, device_id)

    # History recorded by the previous version is still attached to the entity.
    history = await _history(hass, temperature, since)
    assert history[:3] == ["18.6", "19.4", "20.2"]
    assert float(history[-1]) == pytest.approx(21.17, abs=0.05)

    # Forwarding the user had enabled stays enabled despite the renamed option key.
    assert entry.options["pocasi_enabled_checkbox"] is True
    assert "pocasi_enabled_chcekbox" not in entry.options
    pocasi_forward.assert_awaited_once()

    # A plain PWS install has nothing to repair after the update.
    assert _our_issues(hass) == set()


async def test_upgrade_from_1_8_pws_rejects_wrong_credentials_as_before(
    hass: HomeAssistant, enable_custom_integrations, hass_client_no_auth
) -> None:
    """The update must not open the endpoint: authentication behaves as it did."""
    assert await async_setup_component(hass, "http", {"http": {}})
    entry, _entity_ids, _device_id = _previous_install(
        hass,
        options={**OPTIONS_1_8_COMMON, "wslink": False, "sensors_to_load": ["outside_temp"]},
        sensors={"outside_temp": "weather_station_sws_12500_outside_temperature"},
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    client = await hass_client_no_auth()
    wrong = await client.get(PWS_URL, params={"ID": STATION_ID, "PASSWORD": "wrong", "tempf": "70.1"})
    missing = await client.get(PWS_URL, params={"tempf": "70.1"})

    assert wrong.status == 401
    assert missing.status == 401


# ---------------------------------------------------------------------------
# 1.8.x, WSLink
# ---------------------------------------------------------------------------


async def test_upgrade_from_1_8_wslink_keeps_entities_and_data_flow(
    hass: HomeAssistant, enable_custom_integrations, hass_client_no_auth
) -> None:
    assert await async_setup_component(hass, "http", {"http": {}})
    since = dt_util.utcnow() - timedelta(hours=1)

    sensors = {
        "outside_temp": "weather_station_sws_12500_outside_temperature",
        "outside_humidity": "weather_station_sws_12500_outside_humidity",
        "indoor_temp": "weather_station_sws_12500_indoor_temperature",
        # 1.8.x exposed the battery as a regular sensor.
        "outside_battery": "weather_station_sws_12500_outside_battery_level",
    }
    entry, entity_ids, device_id = _previous_install(
        hass,
        options={**OPTIONS_1_8_COMMON, "wslink": True, "sensors_to_load": list(sensors)},
        sensors=sensors,
    )
    temperature = entity_ids["outside_temp"]
    await _record_and_restart(hass, temperature, ("3.1", "3.4"))

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    _assert_entities_kept(hass, entry, entity_ids, device_id)

    client = await hass_client_no_auth()
    response = await client.post(
        WSLINK_URL,
        data={
            "wsid": STATION_ID,
            "wspw": STATION_PW,
            "apiver": "0.6",
            "t1cn": "1",
            "t1tem": "11.3",
            "t1hum": "92",
            "t1bat": "1",
            "intem": "22.5",
        },
    )
    assert response.status == 200
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)

    assert float(hass.states.get(temperature).state) == pytest.approx(11.3)
    assert hass.states.get(entity_ids["outside_humidity"]).state == "92"
    assert float(hass.states.get(entity_ids["indoor_temp"]).state) == pytest.approx(22.5)
    _assert_entities_kept(hass, entry, entity_ids, device_id)

    history = await _history(hass, temperature, since)
    assert history[:2] == ["3.1", "3.4"]
    assert float(history[-1]) == pytest.approx(11.3)

    # The old battery sensor keeps working so automations built on it do not break...
    battery = hass.states.get(entity_ids["outside_battery"])
    assert battery is not None
    assert battery.state not in (STATE_UNAVAILABLE, "unknown")
    # ...and the user is told, not surprised, that it will be replaced.
    assert _our_issues(hass) == {"legacy_battery_sensor_deprecated"}


# ---------------------------------------------------------------------------
# 2.0.0pre1, Ecowitt station
# ---------------------------------------------------------------------------


ECOWITT_UPLOAD: dict[str, str] = {
    "PASSKEY": "A1B2C3D4E5F6",
    "stationtype": "GW1000B_V1.6.8",
    "model": "GW1000",
    "freq": "868M",
    "dateutc": "2026-07-26 01:09:02",
    "tempf": "43.2",
    "humidity": "40",
}


async def test_upgrade_from_pre1_ecowitt_needs_one_choice_then_data_flows(
    hass: HomeAssistant, enable_custom_integrations, hass_client_no_auth
) -> None:
    """The one upgrade path that is not hands-off, pinned down so it stays deliberate.

    pre1 had no protocol switch: Ecowitt was ticked in the options and ran next to the
    PWS / WSLink endpoint. Such an entry carries `ecowitt_enabled` but no
    `legacy_enabled`, which now reads as "both enabled". The two protocols share one
    set of entities, so only one is wired up - the legacy one - and a Repairs issue
    tells the user to choose. Until they do, the Ecowitt station is turned away.

    Nothing is lost in the meantime: the entities stay, and unticking the legacy
    endpoint brings the data back into the same entities.
    """
    assert await async_setup_component(hass, "http", {"http": {}})

    sensors = {
        "outside_temp": "weather_station_sws_12500_outside_temperature",
        "outside_humidity": "weather_station_sws_12500_outside_humidity",
    }
    entry, entity_ids, device_id = _previous_install(
        hass,
        options={
            "API_ID": STATION_ID,
            "API_KEY": STATION_PW,
            "wslink": False,
            "dev_debug_checkbox": False,
            "ecowitt_enabled": True,
            "ecowitt_webhook_id": WEBHOOK_ID,
            "sensors_to_load": list(sensors),
        },
        sensors=sensors,
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    _assert_entities_kept(hass, entry, entity_ids, device_id)

    client = await hass_client_no_auth()

    # Right after the update: Ecowitt is ignored, and the user is told why.
    turned_away = await client.post(ECOWITT_URL, data=ECOWITT_UPLOAD)
    assert turned_away.status == 400
    assert "protocol_conflict" in _our_issues(hass)

    # The user follows the Repairs notice and switches the legacy endpoint off.
    hass.config_entries.async_update_entry(entry, options={**entry.options, "legacy_enabled": False})
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    accepted = await client.post(ECOWITT_URL, data=ECOWITT_UPLOAD)
    assert accepted.status == 200
    await hass.async_block_till_done()

    assert float(hass.states.get(entity_ids["outside_temp"]).state) == pytest.approx(6.22, abs=0.05)
    assert hass.states.get(entity_ids["outside_humidity"]).state == "40"
    _assert_entities_kept(hass, entry, entity_ids, device_id)
    assert "protocol_conflict" not in _our_issues(hass)
