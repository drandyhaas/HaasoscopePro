#!/usr/bin/env python3
"""
Checks that the firmware version the software says it comes with (ScopeState.firmware_in_software) is the one in the
firmware source (`version` and `version_minor` in command_processor.v). The software offers boards with older firmware
an update to the firmware file in the repository, so the two must change together when the firmware is rebuilt.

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
    in_software = tuple(ScopeState(1, 2).firmware_in_software)
    in_source = firmware_source_version()
    assert in_software == in_source, (f"scope_state.py says the software comes with firmware {in_software}, but "
                                      f"command_processor.v is version {in_source}: update firmware_in_software")


def test_firmware_file_present():
    rpd = os.path.join(SOFTWARE_DIR, "..", "adc board firmware", "output_files", "coincidence_auto.rpd")
    assert os.path.getsize(rpd) > 100000, f"{rpd} is missing or too small"


if __name__ == "__main__":
    for test in (test_firmware_version_matches_source, test_firmware_file_present):
        test()
        print(f"ok   {test.__name__}")
    print("all passed")
