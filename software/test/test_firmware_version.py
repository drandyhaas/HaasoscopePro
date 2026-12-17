#!/usr/bin/env python3
"""
Checks the version convention: software 33.x works with firmware 33, and comes with it. So the firmware version in the
firmware source (`version` in command_processor.v, whose `version_minor` stays 0) must be the software's major version
(ScopeState.softwareversion, from which ScopeState.firmware_in_software is taken). The software offers boards with
older firmware the firmware file in the repository, so the two must change together.

Usage (from the software directory):  python test/test_firmware_version.py   (or: python -m pytest test/test_firmware_version.py)
"""

import os
import re
import sys

SOFTWARE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SOFTWARE_DIR)
from scope_state import ScopeState


def firmware_source_version():
    path = os.path.join(SOFTWARE_DIR, "..", "adc board firmware", "command_processor.v")
    with open(path, encoding="utf-8", errors="replace") as f:
        source = f.read()
    match = re.search(r"\bversion\s*=\s*(\d+)\s*,\s*version_minor\s*=\s*(\d+)", source)
    assert match, f"no 'version = N, version_minor = M' found in {path}"
    return int(match.group(1)), int(match.group(2))


def test_firmware_version_matches_source():
    state = ScopeState(1, 2)
    version, minor = firmware_source_version()
    assert isinstance(state.softwareversion, str), "softwareversion must be text (as a number, 33.10 would be 33.1)"
    assert state.firmware_in_software == int(state.softwareversion.split(".")[0])
    assert version == state.firmware_in_software, (
        f"software {state.softwareversion} must come with firmware {state.firmware_in_software}, but "
        f"command_processor.v is version {version}: change one of them")
    assert minor == 0, f"version_minor in command_processor.v is {minor}: firmware has no minor versions (keep it 0)"


def test_firmware_file_present():
    # the factory image, and the application image (the same firmware, compressed; see board.APP_START)
    for name in ("coincidence_auto.rpd", "coincidence_compressed_auto.rpd"):
        rpd = os.path.join(SOFTWARE_DIR, "..", "adc board firmware", "output_files", name)
        assert os.path.getsize(rpd) > 100000, f"{rpd} is missing or too small"


if __name__ == "__main__":
    for test in (test_firmware_version_matches_source, test_firmware_file_present):
        test()
        print(f"ok   {test.__name__}")
    print("all passed")
