"""Tests for the cold-host-reboot warning."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.becker import (
    BOOT_ISSUE_ID,
    _async_warn_after_host_reboot,
)
from custom_components.becker.const import DOMAIN


def test_first_boot_id_is_stored_without_warning() -> None:
    """Installing the feature initializes state without creating a false alarm."""
    hass = Mock()
    store = Mock()
    store.async_load = AsyncMock(return_value=None)
    store.async_save = AsyncMock()

    async def exercise() -> None:
        with (
            patch(
                "custom_components.becker._async_read_host_boot_id",
                AsyncMock(return_value="boot-a"),
            ),
            patch("custom_components.becker.Store", return_value=store),
            patch("custom_components.becker.ir.async_create_issue") as create,
            patch("custom_components.becker.ir.async_delete_issue"),
        ):
            await _async_warn_after_host_reboot(hass)
            create.assert_not_called()

    asyncio.run(exercise())
    store.async_save.assert_awaited_once_with({"boot_id": "boot-a"})


def test_changed_boot_id_creates_persistent_warning() -> None:
    """A real host reboot creates one visible warning with a stable ID."""
    hass = Mock()
    store = Mock()
    store.async_load = AsyncMock(return_value={"boot_id": "boot-a"})
    store.async_save = AsyncMock()

    async def exercise() -> None:
        with (
            patch(
                "custom_components.becker._async_read_host_boot_id",
                AsyncMock(return_value="boot-b"),
            ),
            patch("custom_components.becker.Store", return_value=store),
            patch("custom_components.becker.ir.async_create_issue") as create,
            patch("custom_components.becker.ir.async_delete_issue"),
        ):
            await _async_warn_after_host_reboot(hass)
            create.assert_called_once()
            assert create.call_args.args == (hass, DOMAIN, BOOT_ISSUE_ID)
            assert create.call_args.kwargs["is_persistent"] is True
            assert create.call_args.kwargs["is_fixable"] is True

    asyncio.run(exercise())
    store.async_save.assert_awaited_once_with({"boot_id": "boot-b"})


def test_same_boot_id_does_not_warn_on_core_restart() -> None:
    """Restarting only Home Assistant Core must not create a warning."""
    hass = Mock()
    store = Mock()
    store.async_load = AsyncMock(return_value={"boot_id": "boot-a"})
    store.async_save = AsyncMock()

    async def exercise() -> None:
        with (
            patch(
                "custom_components.becker._async_read_host_boot_id",
                AsyncMock(return_value="boot-a"),
            ),
            patch("custom_components.becker.Store", return_value=store),
            patch("custom_components.becker.ir.async_create_issue") as create,
            patch("custom_components.becker.ir.async_delete_issue"),
        ):
            await _async_warn_after_host_reboot(hass)
            create.assert_not_called()

    asyncio.run(exercise())


def test_reboot_repair_survives_restart_and_acknowledgement(tmp_path) -> None:
    """Use HA's real storage/registry across core restarts and a second host boot."""

    async def start(boot_id):
        hass = HomeAssistant(str(tmp_path))
        await ir.async_load(hass)
        with patch(
            "custom_components.becker._async_read_host_boot_id",
            AsyncMock(return_value=boot_id),
        ):
            await _async_warn_after_host_reboot(hass)
        return hass

    async def stop(hass):
        hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
        await hass.async_block_till_done()
        await hass.async_stop()

    async def exercise():
        hass = await start("boot-a")
        assert ir.async_get(hass).async_get_issue(DOMAIN, BOOT_ISSUE_ID) is None
        await stop(hass)

        hass = await start("boot-b")
        issue = ir.async_get(hass).async_get_issue(DOMAIN, BOOT_ISSUE_ID)
        assert issue is not None and issue.is_persistent
        await stop(hass)

        hass = await start("boot-b")
        assert ir.async_get(hass).async_get_issue(DOMAIN, BOOT_ISSUE_ID) is not None
        ir.async_delete_issue(hass, DOMAIN, BOOT_ISSUE_ID)
        await stop(hass)

        hass = await start("boot-b")
        assert ir.async_get(hass).async_get_issue(DOMAIN, BOOT_ISSUE_ID) is None
        await stop(hass)

        hass = await start("boot-c")
        assert ir.async_get(hass).async_get_issue(DOMAIN, BOOT_ISSUE_ID) is not None
        await stop(hass)

    asyncio.run(exercise())
