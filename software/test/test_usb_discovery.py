#!/usr/bin/env python3
"""
Checks that the search for boards (usbs.connectdevices) opens only FTDI devices described as "HaasoscopePro USB2",
taking the description from the driver's list of devices, so that other FTDI devices (such as a Haasoscope's USB2 hat,
which another program may be using) are never opened, and the warning about a board order in which triggers can't get
back (usbs.unterminated_links: board revisions). Uses a fake FTDI driver: no hardware needed.

Usage (from the software directory):  python test/test_usb_discovery.py   (or: python -m pytest test/test_usb_discovery.py)
"""

import os
import sys

SOFTWARE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SOFTWARE_DIR)
import usbs

# (serial, description) as the driver lists them; a device another program has open is listed without them
DEVICES = [
    (b"FT9OSK9J_v1.10", b"HaasoscopePro USB2"),
    (b"00000000", b"USB-Blaster"),
    (b"A", b"Titanium Ti375C529 Dev Board A"),
    (b"FT84FX75", b"Haasoscope USB2"),
    (b"", b""),
    (b"FT9OPN18_v1.10", b"HaasoscopePro USB2"),
    (b"FTA353O3_v1.24", b"HaasoscopePro USB2"),
]


class FakeDriver:
    class DeviceError(Exception):
        pass

    @staticmethod
    def createDeviceInfoList():
        return len(DEVICES)

    @staticmethod
    def getDeviceInfoDetail(devnum=0, update=True):
        serial, description = DEVICES[devnum]
        return {"index": devnum, "flags": 0 if serial else 1, "type": 8, "id": 0x4036014, "location": 0,
                "serial": serial, "description": description}

    @staticmethod
    def listDevices():  # (serials only: searching by these meant opening each device to see what it is)
        return [serial for serial, _ in DEVICES if serial]


OPENED = []


class FakeBoard:
    def __init__(self, device_name, serial):
        OPENED.append(serial)
        self.serial = serial
        self.good = device_name == "HaasoscopePro USB2"


def search(nmax=100):
    saved = usbs.ftd2xx, usbs.FTD2XX_ERROR, usbs.UsbFt232hSync245mode, usbs.oldbytes
    usbs.ftd2xx, usbs.FTD2XX_ERROR, usbs.UsbFt232hSync245mode = FakeDriver, None, FakeBoard
    usbs.oldbytes = lambda usb: 0
    OPENED.clear()
    try:
        return usbs.connectdevices(nmax)
    finally:
        usbs.ftd2xx, usbs.FTD2XX_ERROR, usbs.UsbFt232hSync245mode, usbs.oldbytes = saved


def test_only_haasoscopepro_boards_are_opened():
    boards = search()
    assert OPENED == [b"FT9OSK9J_v1.10", b"FT9OPN18_v1.10", b"FTA353O3_v1.24"], OPENED
    assert [b.serial for b in boards] == OPENED


def test_nmax():
    boards = search(nmax=2)
    assert OPENED == [b"FT9OSK9J_v1.10", b"FT9OPN18_v1.10"], OPENED
    assert len(boards) == 2


class Board:
    def __init__(self, serial):
        self.serial = serial


def chain(*serials):
    return [Board(s) for s in serials]


def test_board_revision():
    assert usbs.board_revision(Board(b"FT9OSK9J_v1.10")) == (1, 10)
    assert usbs.board_revision(Board(b"FTA353O3_v1.24")) == (1, 24)
    assert usbs.board_revision(Board(b"FTABCDEF")) is None


def test_unterminated_links():
    # a board of v1.23 or later right after an older one: nothing terminates the backward line between them
    assert usbs.unterminated_links(chain(b"FT9OSK9J_v1.10", b"FT9OPN18_v1.10", b"FTA353O3_v1.24")) == [1]
    assert usbs.unterminated_links(chain(b"FT9OSK9J_v1.10", b"FTA353O3_v1.24", b"FT9OPN18_v1.10")) == [0]
    assert usbs.unterminated_links(chain(b"FT9OSK9J_v1.10", b"FTABCDEF")) == [0]  # (no revision: newer than v1.2x)
    # the newer boards first, or all of one kind: fine
    assert usbs.unterminated_links(chain(b"FTA353O3_v1.24", b"FT9OSK9J_v1.10", b"FT9OPN18_v1.10")) == []
    assert usbs.unterminated_links(chain(b"FTABCDEF", b"FTA353O3_v1.24", b"FT9OSK9J_v1.10")) == []
    assert usbs.unterminated_links(chain(b"FT9OSK9J_v1.10", b"FT9OPN18_v1.10")) == []
    assert usbs.unterminated_links(chain(b"FTA353O3_v1.24")) == []
    assert usbs.unterminated_links([]) == []
    assert usbs.chain_wiring_warning(chain(b"FTA353O3_v1.24", b"FT9OSK9J_v1.10")) == ""


def test_dummy_boards_left_out():
    dummy = object.__new__(usbs.UsbSocketAdapter)
    dummy.serial = b"localhost:9998"
    assert usbs.unterminated_links([Board(b"FT9OSK9J_v1.10"), dummy]) == []


def test_warning_names_the_boards():
    text = usbs.chain_wiring_warning(chain(b"FT9OSK9J_v1.10", b"FT9OPN18_v1.10", b"FTA353O3_v1.24"))
    assert "Board 2 (FTA353O3, v1.24) comes right after board 1 (FT9OPN18, v1.10)" in text, text
    assert "first" in text and "board 0" not in text, text


if __name__ == "__main__":
    for test in (test_only_haasoscopepro_boards_are_opened, test_nmax, test_board_revision, test_unterminated_links,
                 test_dummy_boards_left_out, test_warning_names_the_boards):
        test()
        print(f"ok   {test.__name__}")
    print("all passed")
