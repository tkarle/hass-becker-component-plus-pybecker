"""Smoke tests against each supported Home Assistant test target."""

from __future__ import annotations

from importlib.metadata import version

from awesomeversion import AwesomeVersion

from custom_components import becker
from custom_components.becker import config_flow, cover, rf_device


def test_supported_home_assistant_imports() -> None:
    """Load every HA-facing integration module on the target Core version."""
    assert becker and config_flow and cover and rf_device
    assert AwesomeVersion(version("homeassistant")) >= AwesomeVersion("2026.10.2")
