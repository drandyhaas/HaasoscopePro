#!/usr/bin/env python3
"""
Checks that the search for boards (usbs.connectdevices) opens only FTDI devices described as "HaasoscopePro USB2",
taking the description from the driver's list of devices, so that other FTDI devices (such as a Haasoscope's USB2 hat,
which another program may be using) are never opened. Uses a fake FTDI driver: no hardware needed.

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


if __name__ == "__main__":
    for test in (test_only_haasoscopepro_boards_are_opened, test_nmax):
        test()
        print(f"ok   {test.__name__}")
    print("all passed")
