"""Run calendar lifecycle checks without test_behavior's global HA module stubs."""
import subprocess
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from unittest import SkipTest


def test_calendar_startup_real_ha_subprocess():
    try:
        installed = version("homeassistant")
    except PackageNotFoundError:
        installed = "not installed"
    if installed != "2026.12.0" or sys.version_info != (3, 14, 10, "final", 0):
        raise SkipTest(
            "Calendar lifecycle smoke requires HA Core 2026.12.0 / Python 3.14.10; "
            f"found HA Core {installed} / Python {sys.version.split()[0]}"
        )
    result = subprocess.run(
        [sys.executable, str(Path(__file__).with_name("smoke_calendar_startup_ha.py"))],
        capture_output=True, text=True, timeout=40, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Calendar startup/lifecycle smoke passed" in result.stdout
