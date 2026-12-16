#!/usr/bin/env python3
"""
Checks the firmware update (HardwareController.update_firmware) against a fake board that answers the USB byte stream
the way firmware 33 does, with faults put in: a write the board reports as failed, a send that gets only part of a
command out, a board that stops answering, and a flash that reads back wrong. In every case the update must stop
without telling the board to load the new firmware, leave the board answering (unless it stopped), and say so; a
fault that a retry gets past must still give a verified update.

Usage (from the software directory):  python test/test_flash_update.py   (or: python -m pytest test/test_flash_update.py)
"""

import os
import sys
import types

SOFTWARE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SOFTWARE_DIR)
import board  # noqa: E402
from hardware_controller import HardwareController  # noqa: E402
from utils import reverse_bits  # noqa: E402

FIRMWARE = os.path.join(SOFTWARE_DIR, "..", "adc board firmware", "output_files", "coincidence_auto.rpd")


class FakeBoard:
    """A board on USB, as firmware 33 answers it: 8-byte commands in, 4-byte replies out. Faults: fail_writes (byte
    addresses whose first write gets the EE0000EE reply and isn't done), short_send_at (the send of the write of this
    byte gets only 3 bytes out, once), dead_after (stop answering once this byte is written), corrupt_at (this byte
    reads back wrong)."""

    def __init__(self, fail_writes=(), short_send_at=None, dead_after=None, corrupt_at=None):
        self.flash = bytearray(b"\xff" * (2 ** 21))
        self.inbuf = bytearray()
        self.out = bytearray()
        self.fail_writes = set(fail_writes)
        self.short_send_at = short_send_at
        self.dead_after = dead_after
        self.corrupt_at = corrupt_at
        self.dead = False
        self.reloaded = False
        self.erased = False
        self.clkswitch = 0
        self._recv_timeout = 1000

    # --- the USB device's methods, as the software uses them
    def set_recv_timeout(self, ms):
        self._recv_timeout = ms

    def send(self, data):
        if self.dead:
            return 0
        if self.short_send_at is not None and len(data) == 8 and data[0] == 16 and \
                (data[1] << 16 | data[2] << 8 | data[3]) == self.short_send_at:
            self.short_send_at = None
            data = data[:3]
        self.inbuf += data
        while len(self.inbuf) >= 8:
            command, self.inbuf = bytes(self.inbuf[:8]), self.inbuf[8:]
            self.execute(command)
        return len(data)

    def recv(self, n):
        res, self.out = bytes(self.out[:n]), self.out[n:]
        return res

    def wait(self, seconds):
        """Time passes: a partly received command is dropped after 0.5 s."""
        if seconds >= 0.5:
            self.inbuf.clear()

    # --- the firmware
    def reply(self, value):
        self.out += value.to_bytes(4, "little")

    def execute(self, c):
        op = c[0]
        if op == 16:  # write
            address = c[1] << 16 | c[2] << 8 | c[3]
            if c[5:8] != bytes([100, 101, 102]):
                return self.reply(201)
            if address in self.fail_writes:
                self.fail_writes.discard(address)
                return self.reply(0xEE0000EE)
            self.flash[address] &= reverse_bits(c[4])  # flash bits only go from 1 to 0
            self.reply(200)
            if self.dead_after is not None and address >= self.dead_after:
                self.dead = True
        elif op == 15:  # read
            address = c[1] << 16 | c[2] << 8 | c[3]
            value = self.flash[address] ^ (1 if address == self.corrupt_at else 0)
            self.reply(reverse_bits(value))
        elif op == 17:  # bulk erase
            if c[5:8] != bytes([100, 101, 102]):
                return self.reply(223)
            self.flash[:] = b"\xff" * len(self.flash)
            self.erased = True
            self.reply(222)
        elif op == 14:  # read a register: 13 is flash busy
            self.reply(0 if c[1] == 13 else 0)
        elif op == 2:
            if c[1] == 0:
                self.reply(33)
            elif c[1] == 9:  # clock out enable
                self.reply(1)
            elif c[1] == 19:  # reload from flash, only with the software's padding
                if c[3] == 0 and c[4:8] == bytes([100, 100, 100, 100]):
                    self.reloaded = bool(c[2] & 1)
                    self.reply(999)
                else:
                    self.reply(998)
            else:
                self.reply(0)
        elif op == 7:
            if c[4:8] == bytes([99, 99, 99, 99]):
                self.clkswitch ^= 1
            self.reply(self.clkswitch)
        # other opcodes: no reply


def run_update(fake, verify_only=False):
    """Runs HardwareController.update_firmware on one fake board, with time.sleep going to the fake board."""
    controller = types.SimpleNamespace(usbs=[fake], num_board=1, FLASH_ERASE_TIMEOUT=60)
    controller._write_and_verify_firmware = types.MethodType(HardwareController._write_and_verify_firmware, controller)
    real_sleep = board.time.sleep
    board.time.sleep = fake.wait
    try:
        return HardwareController.update_firmware(controller, 0, verify_only=verify_only)
    finally:
        board.time.sleep = real_sleep


def firmware_size():
    return os.path.getsize(FIRMWARE)


def test_update_works():
    fake = FakeBoard()
    ok, message = run_update(fake)
    assert ok and fake.reloaded and fake.erased, message
    with open(FIRMWARE, "rb") as f:
        assert fake.flash[:firmware_size()] == f.read()


def test_failed_write_is_retried():
    fake = FakeBoard(fail_writes=[5000, 300000])
    ok, message = run_update(fake)
    assert ok and fake.reloaded, message


def test_short_send_is_retried():
    fake = FakeBoard(short_send_at=123456)
    ok, message = run_update(fake)
    assert ok and fake.reloaded, message
    assert fake.clkswitch == 0


def test_write_that_keeps_failing_stops_the_update():
    fake = FakeBoard()
    fake.fail_writes = AlwaysContains(204800)
    ok, message = run_update(fake)
    assert not ok and not fake.reloaded, message
    assert "byte 204800" in message and "try the update again" in message, message
    assert board.flash_resync(fake), "the board should still answer"


def test_board_that_stops_answering():
    fake = FakeBoard(dead_after=204800)
    ok, message = run_update(fake)
    assert not ok and not fake.reloaded, message
    assert "no longer answers" in message, message


def test_bad_verify_does_not_reload():
    fake = FakeBoard(corrupt_at=777777)
    ok, message = run_update(fake)
    assert not ok and not fake.reloaded, message
    assert "byte 777777" in message, message
    ok, message = run_update(FakeBoard(corrupt_at=10), verify_only=True)
    assert not ok and message.startswith("Verification failed"), message


class AlwaysContains(set):
    """A set of write addresses that fail every time (discard does nothing)."""
    def __init__(self, address):
        super().__init__([address])

    def discard(self, address):
        pass


if __name__ == "__main__":
    tests = [(name, f) for name, f in sorted(globals().items()) if name.startswith("test_") and callable(f)]
    failed = 0
    for name, f in tests:
        try:
            f()
            print(f"PASS {name}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL {name}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
