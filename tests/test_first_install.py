"""First-install safety, with real HA flows/SQLite and no radio hardware."""

from __future__ import annotations

import asyncio
import hashlib
import os
from contextlib import asynccontextmanager
from types import MappingProxyType
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.const import CONF_COVERS, CONF_DEVICE, CONF_FILENAME, CONF_FRIENDLY_NAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.becker import config_flow as cf
from custom_components.becker.const import CONF_CHANNEL, CONF_COVER_TYPE, DOMAIN
from custom_components.becker.pybecker.database import Database
from custom_components.becker.rf_device import PyBecker


def test_fresh_database_is_complete_unconfigured_and_private(tmp_path):
    filename = tmp_path / "new.db"
    info = cf.create_new_database(str(tmp_path), str(filename))
    assert not info.configured_units
    assert filename.stat().st_mode & 0o777 == 0o600
    with Database(str(filename)) as database:
        units = database.get_all_units(configured_only=False)
        assert len(units) == 5
        assert all(not unit.configured and unit.increment == 0 for unit in units)
    assert list(tmp_path.iterdir()) == [filename]


def test_fresh_database_never_replaces_counter_state_or_symlinks(tmp_path):
    filename = tmp_path / "existing.db"
    with Database(str(filename)) as database:
        database.reserve(2, 123, configure=True)
    digest = hashlib.sha256(filename.read_bytes()).digest()
    for path in [filename, tmp_path / "alias.db", tmp_path / "broken.db"]:
        if path.name == "alias.db":
            path.symlink_to(filename)
        if path.name == "broken.db":
            path.symlink_to(tmp_path / "missing.db")
        with pytest.raises(FileExistsError):
            cf.create_new_database(str(tmp_path), str(path))
    assert hashlib.sha256(filename.read_bytes()).digest() == digest
    assert not (tmp_path / "missing.db").exists()


def test_database_creation_cannot_escape_config_directory(tmp_path):
    inside = tmp_path / "config"
    inside.mkdir()
    (inside / "outside").symlink_to(tmp_path, target_is_directory=True)
    for filename in [tmp_path / "outside.db", inside / "outside" / "outside.db"]:
        with pytest.raises(cf.DatabaseOutsideConfigError):
            cf.create_new_database(str(inside), str(filename))
    assert not (tmp_path / "outside.db").exists()


def test_racing_creation_preserves_the_other_file_and_cleans_temporary(tmp_path, monkeypatch):
    filename = tmp_path / "new.db"
    real_link = os.link

    def race(source, destination):
        filename.write_bytes(b"another owner")
        real_link(source, destination)

    monkeypatch.setattr(cf.os, "link", race)
    with pytest.raises(FileExistsError):
        cf.create_new_database(str(tmp_path), str(filename))
    assert filename.read_bytes() == b"another owner"
    assert list(tmp_path.iterdir()) == [filename]


def test_failed_initialization_leaves_no_database(tmp_path, monkeypatch):
    monkeypatch.setattr(cf, "Database", Mock(side_effect=OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        cf.create_new_database(str(tmp_path), "new.db")
    assert not list(tmp_path.iterdir())


def test_new_hub_requires_confirmation_and_preserves_existing_database(tmp_path):
    async def exercise():
        hass = HomeAssistant(str(tmp_path))
        hass.config_entries = ConfigEntries(hass, {})
        flow = cf.BeckerConfigFlow()
        flow.hass = hass
        flow.context = {"source": "user"}
        filename = tmp_path / "new.db"
        data = {CONF_DEVICE: "/dev/null", CONF_FILENAME: str(filename)}
        try:
            menu = await flow.async_step_user()
            assert menu["type"] is FlowResultType.MENU
            result = await flow.async_step_new_hub(data)
            assert result["errors"]["base"] == "new_database_not_confirmed"
            assert not filename.exists()
            result = await flow.async_step_new_hub({**data, "confirm_new_database": True})
            assert result["type"] is FlowResultType.CREATE_ENTRY
            assert result["data"][CONF_COVERS] == {}
            digest = filename.read_bytes()
            result = await flow.async_step_new_hub({**data, "confirm_new_database": True})
            assert result["errors"][CONF_FILENAME] == "database_exists"
            assert filename.read_bytes() == digest
        finally:
            await hass.async_stop()

    asyncio.run(exercise())


def test_missing_device_does_not_create_new_database(tmp_path):
    async def exercise():
        hass = HomeAssistant(str(tmp_path))
        hass.config_entries = ConfigEntries(hass, {})
        flow = cf.BeckerConfigFlow()
        flow.hass = hass
        flow.context = {"source": "user"}
        try:
            result = await flow.async_step_new_hub(
                {
                    CONF_DEVICE: "/dev/does-not-exist-becker",
                    CONF_FILENAME: str(tmp_path / "new.db"),
                    "confirm_new_database": True,
                }
            )
            assert result["errors"][CONF_DEVICE] == "device_not_found"
            assert not (tmp_path / "new.db").exists()
        finally:
            await hass.async_stop()

    asyncio.run(exercise())


@asynccontextmanager
async def options_env(tmp_path, monkeypatch, *, real_worker=False):
    filename = tmp_path / "new.db"
    cf.create_new_database(str(tmp_path), str(filename))
    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = ConfigEntries(hass, {})
    await hass.config_entries.async_initialize()
    device = "loop://" if real_worker else "/dev/null"
    entry = ConfigEntry(
        domain=DOMAIN,
        title="Becker",
        entry_id="first-install",
        version=1,
        minor_version=1,
        data={CONF_DEVICE: device, CONF_FILENAME: str(filename), CONF_COVERS: {}},
        options={},
        source="user",
        unique_id="becker-centronic-usb",
        discovery_keys=MappingProxyType({}),
        subentries_data=[],
    )
    with patch.object(hass.config_entries, "async_setup", AsyncMock(return_value=True)):
        await hass.config_entries.async_add(entry)
    controller = Mock()

    async def pair(channel):
        # Simulate only the worker's durable reservation, not receiver feedback.
        with Database(str(filename)) as database:
            database.reserve(int(channel.split(":")[0]), 6, configure=True)

    controller.pair = AsyncMock(side_effect=pair)
    if real_worker:
        await PyBecker.async_setup(
            hass, device=device, filename=str(filename), require_existing_database=True
        )
        controller = PyBecker.becker
    else:
        monkeypatch.setattr(PyBecker, "becker", controller)
        monkeypatch.setattr(PyBecker, "_hass", hass)
        monkeypatch.setattr(PyBecker, "_filename", str(filename))
        monkeypatch.setattr(PyBecker, "_device", device)
    flow = cf.BeckerOptionsFlow()
    flow.hass = hass
    flow.handler = entry.entry_id
    try:
        yield flow, controller, filename
    finally:
        if real_worker:
            await PyBecker.async_shutdown()
            await hass.async_block_till_done()
        await hass.async_stop()


COVER = {CONF_CHANNEL: "2:3", CONF_FRIENDLY_NAME: "New blind", CONF_COVER_TYPE: "blind"}


def test_pairing_requires_readiness_then_physical_acknowledgement(tmp_path, monkeypatch):
    async def exercise():
        async with options_env(tmp_path, monkeypatch) as (flow, controller, filename):
            await flow.async_step_init()
            result = await flow.async_step_pair_cover(COVER)
            assert result["errors"]["base"] == "pairing_not_ready"
            controller.pair.assert_not_awaited()
            result = await flow.async_step_pair_cover({**COVER, "receiver_ready": True})
            assert result["step_id"] == "confirm_pairing"
            controller.pair.assert_awaited_once_with("2:3")
            # A stale duplicate submit must not send another TRAIN sequence.
            await flow.async_step_pair_cover({**COVER, "receiver_ready": True})
            result = await flow.async_step_confirm_pairing({"receiver_confirmed": False})
            assert result["errors"]["base"] == "receiver_not_confirmed"
            assert not flow.config_entry.options
            result = await flow.async_step_confirm_pairing({"receiver_confirmed": True})
            assert result["type"] is FlowResultType.CREATE_ENTRY
            cover = result["data"][CONF_COVERS]["new_blind"]
            assert cover[CONF_CHANNEL] == "2:3"
            assert cover[CONF_COVER_TYPE] == "blind"
            controller.pair.assert_awaited_once()
            with Database(str(filename)) as database:
                assert database.get_unit(2).increment == 6

    asyncio.run(exercise())


def test_failed_pairing_does_not_create_cover_or_automatically_retry(tmp_path, monkeypatch):
    async def exercise():
        async with options_env(tmp_path, monkeypatch) as (flow, controller, _filename):
            controller.pair.side_effect = RuntimeError("write failed")
            result = await flow.async_step_pair_cover({**COVER, "receiver_ready": True})
            assert result["errors"]["base"] == "pairing_failed"
            result = await flow.async_step_confirm_pairing({"receiver_confirmed": True})
            assert result["type"] is FlowResultType.ABORT
            controller.pair.assert_awaited_once()
            assert not flow.config_entry.options

    asyncio.run(exercise())


def test_add_existing_channel_is_radio_neutral_and_keeps_covers(tmp_path, monkeypatch):
    async def exercise():
        async with options_env(tmp_path, monkeypatch) as (flow, controller, filename):
            with Database(str(filename)) as database:
                database.reserve(2, 120, configure=True)
            original = {"old": {CONF_CHANNEL: "2:1", CONF_FRIENDLY_NAME: "Old"}}
            flow.hass.config_entries.async_update_entry(
                flow.config_entry, options={CONF_COVERS: original}
            )
            before = filename.read_bytes()
            result = await flow.async_step_add_cover(COVER)
            assert result["type"] is FlowResultType.CREATE_ENTRY
            assert result["data"][CONF_COVERS]["old"][CONF_CHANNEL] == "2:1"
            assert result["data"][CONF_COVERS]["new_blind"][CONF_CHANNEL] == "2:3"
            controller.pair.assert_not_awaited()
            assert filename.read_bytes() == before

    asyncio.run(exercise())


def test_pairing_rejects_wrong_active_hub(tmp_path, monkeypatch):
    async def exercise():
        async with options_env(tmp_path, monkeypatch) as (flow, controller, _filename):
            monkeypatch.setattr(PyBecker, "_filename", "/another/database.db")
            result = await flow.async_step_pair_cover({**COVER, "receiver_ready": True})
            assert result["errors"]["base"] == "hub_not_ready"
            controller.pair.assert_not_awaited()

    asyncio.run(exercise())


def test_concurrent_pairing_submissions_send_once(tmp_path, monkeypatch):
    async def exercise():
        async with options_env(tmp_path, monkeypatch) as (flow, controller, _filename):
            data = {**COVER, "receiver_ready": True}
            results = await asyncio.gather(
                flow.async_step_pair_cover(data), flow.async_step_pair_cover(data)
            )
            assert all(result["step_id"] == "confirm_pairing" for result in results)
            controller.pair.assert_awaited_once_with("2:3")

    asyncio.run(exercise())


def test_hub_change_during_acknowledgement_does_not_add_cover(tmp_path, monkeypatch):
    async def exercise():
        async with options_env(tmp_path, monkeypatch) as (flow, controller, _filename):
            await flow.async_step_pair_cover({**COVER, "receiver_ready": True})
            flow.hass.config_entries.async_update_entry(
                flow.config_entry, options={CONF_DEVICE: "/dev/other-stick"}
            )
            result = await flow.async_step_confirm_pairing({"receiver_confirmed": True})
            assert result["type"] is FlowResultType.ABORT
            assert result["reason"] == "hub_changed"
            assert CONF_COVERS not in flow.config_entry.options
            controller.pair.assert_awaited_once()

    asyncio.run(exercise())


def test_empty_hub_and_pairing_with_real_loopback_worker(tmp_path, monkeypatch):
    """The new hub starts without covers; UI pairing uses the real serial worker."""

    async def exercise():
        async with options_env(tmp_path, monkeypatch, real_worker=True) as (
            flow,
            controller,
            filename,
        ):
            assert await controller.list_units() == []
            result = await flow.async_step_pair_cover({**COVER, "receiver_ready": True})
            assert result["step_id"] == "confirm_pairing"
            result = await flow.async_step_confirm_pairing({"receiver_confirmed": True})
            assert result["type"] is FlowResultType.CREATE_ENTRY
            assert result["data"][CONF_COVERS]["new_blind"][CONF_CHANNEL] == "2:3"
            with Database(str(filename)) as database:
                assert database.get_unit(2).increment == 6

    asyncio.run(exercise())
