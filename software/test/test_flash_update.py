#!/usr/bin/env python3
"""
Checks the firmware update (HardwareController.update_firmware) against a fake board that answers the USB byte stream
the way firmware 33 does, with faults put in: a write the board reports as failed, a send that gets only part of a
command out, a board that stops answering, and a flash that reads back wrong. In every case the update must stop
without telling the board to load the new firmware, leave the board answering (unless it stopped), and say so; a
fault that a retry gets past must still give a verified update. Both for firmware with one image (and a board whose
firmware is that old: the update writes the whole flash, the factory image and then the application image), and for
firmware with two (the update writes only the application image, and the marker after it last, so that a failed
update leaves the board able to start its backup firmware, the factory image; see "Two firmware images" in
command_processor.v).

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

FIRMWARE = os.path.join(SOFTWARE_DIR, "..", "adc board firmware", "output_files", board.FIRMWARE_FILE)
APPLICATION = os.path.join(SOFTWARE_DIR, "..", "adc board firmware", "output_files", board.APPLICATION_FILE)


class FakeBoard:
    """A board on USB, as firmware 33 answers it: 8-byte commands in, 4-byte replies out. two_images: the firmware has
    two images (it answers command 2,24, erases sectors, and writes below the application image only after a bulk
    erase), and runs the application image if application (else the factory image, started for reason). Faults:
    fail_writes (flash addresses whose first write gets the EE0000EE reply and isn't done), short_send_at (the send of
    the write of this address gets only 3 bytes out, once), dead_after (stop answering once this address is written),
    corrupt_at (this address reads back wrong)."""

    def __init__(self, fail_writes=(), short_send_at=None, dead_after=None, corrupt_at=None, two_images=False,
                 application=True, reason=0, version=33, app_fails=False, after_one_image="watchdog"):
        self.flash = bytearray(b"\xff" * (2 ** 21))
        self.two_images = two_images
        self.application = application
        self.reason = reason
        self.version = version
        self.app_fails = app_fails  # (the application image doesn't load after a reload: CRC error)
        self.watchdog_on = False    # (the application image runs with the FPGA's watchdog on)
        self.after_one_image = after_one_image  # what a board did after the update from firmware with one image:
        # "watchdog" (the new firmware ran with the watchdog on) or "ran_out" (the watchdog had already restarted the
        # factory image, which stayed, with reason 2)
        self.unlocked = False      # (a bulk erase was done)
        self.sectors_erased = []
        self.writes = 0            # flash writes done, and when the marker's first byte and the last byte below it were
        self.marker_written_at = None
        self.last_app_write_at = None
        self.inbuf = bytearray()
        self.out = bytearray()
        self.fail_writes = set(fail_writes)
        self.short_send_at = short_send_at
        self.dead_after = dead_after
        self.corrupt_at = corrupt_at
        self.dead = False
        self.reloaded = False
        self.reloads = 0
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
            if self.two_images and address < board.APP_START and not self.unlocked:
                return self.reply(202)
            self.flash[address] &= reverse_bits(c[4])  # flash bits only go from 1 to 0
            self.writes += 1
            if address == board.MARKER_ADDR:
                self.marker_written_at = self.writes
            elif address < board.MARKER_ADDR:
                self.last_app_write_at = self.writes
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
            self.unlocked = True
            self.reply(222)
        elif op == 18 and self.two_images:  # sector erase
            if c[2:8] != bytes([0, 0, 99, 100, 101, 102]) or not board.APP_FIRST_SECTOR <= c[1] <= board.MARKER_SECTOR:
                return self.reply(225)
            self.flash[c[1] * 65536:(c[1] + 1) * 65536] = b"\xff" * 65536
            self.sectors_erased.append(c[1])
            self.reply(224)
        elif op == 14:  # read a register: 13 is flash busy
            self.reply(0 if c[1] == 13 else 0)
        elif op == 2:
            if c[1] == 0:
                self.reply(self.version)
            elif c[1] == 24 and self.two_images:  # boot status
                marker = self.flash[board.MARKER_ADDR:board.MARKER_ADDR + 4] == board.MARKER
                mode = (3 if self.watchdog_on else 1) if self.application else 0
                self.reply(1 << 31 | 1 << 30 | 1 << 29 | self.application << 28 | marker << 27 | self.unlocked << 24
                           | mode << 22 | (0 if self.application else self.reason) << 16)
            elif c[1] == 9:  # clock out enable
                self.reply(1)
            elif c[1] == 19:  # reload from flash, only with the software's padding
                if c[3] == 0 and c[4:8] == bytes([100, 100, 100, 100]):
                    self.reloaded = bool(c[2] & 1)
                    if self.reloaded:
                        self.reloads += 1
                        marker = self.flash[board.MARKER_ADDR:board.MARKER_ADDR + 4] == board.MARKER
                        if not self.two_images:  # (the update from firmware with one image: see after_one_image)
                            if marker:
                                self.two_images, self.version = True, 33
                                if self.after_one_image == "watchdog":
                                    self.application, self.watchdog_on = True, True
                                else:
                                    self.application, self.reason = False, 2
                        else:  # the factory image starts the application image (also after a reload from it), with
                            started = marker and not self.app_fails  # the watchdog off
                            self.application, self.reason = started, 0 if started else 8 if marker else 4
                            self.watchdog_on = False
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
    controller = HardwareController.__new__(HardwareController)  # (without its thread pool and Qt signals)
    controller.usbs, controller.num_board = [fake], 1
    controller.state = types.SimpleNamespace(firmwareversion=[fake.version])
    real_sleep = board.time.sleep
    board.time.sleep = fake.wait
    try:
        return HardwareController.update_firmware(controller, 0, verify_only=verify_only)
    finally:
        board.time.sleep = real_sleep


def firmware_size():
    return os.path.getsize(FIRMWARE)


def read(path):
    with open(path, "rb") as f:
        return f.read()


def marker(fake):
    return fake.flash[board.MARKER_ADDR:board.MARKER_ADDR + len(board.MARKER)]


def test_update_works():
    """Firmware with one image: the whole flash is written, the factory image and the application image."""
    fake = FakeBoard()
    ok, message = run_update(fake)
    assert ok and fake.reloaded and fake.erased, message
    # (the new firmware came up with the watchdog on, as on a board: the software had the board restart)
    assert fake.application and not fake.watchdog_on, message
    assert fake.reloads == 2 and "But" not in message, (fake.reloads, message)
    assert fake.flash[:firmware_size()] == read(FIRMWARE)
    application = read(APPLICATION)
    assert fake.flash[board.APP_START:board.APP_START + len(application)] == application
    assert marker(fake) == board.MARKER and fake.marker_written_at > fake.last_app_write_at


def test_update_of_older_firmware():
    """Firmware older than 33 isn't asked for its boot status (which it doesn't know)."""
    fake = FakeBoard(version=32, after_one_image="ran_out")
    ok, message = run_update(fake)
    assert ok and fake.reloaded and fake.erased, message
    assert marker(fake) == board.MARKER
    # (the watchdog had restarted the new factory image, which stayed: the software had it start the main firmware)
    assert fake.application and not fake.watchdog_on and fake.reloads == 2 and "But" not in message, message


def test_files_fit():
    """The firmware files fit in the flash beside each other (see board.APP_START)."""
    assert firmware_size() <= board.APP_START
    assert os.path.getsize(APPLICATION) <= board.APP_MAX_SIZE
    assert read(FIRMWARE)[:32] == read(APPLICATION)[:32] == b"\xff" * 32  # (both start the usual way)


def two_image_board(**faults):
    """A board with firmware with two images, running the application image, whose flash has an older factory image,
    application image and marker."""
    fake = FakeBoard(two_images=True, **faults)
    fake.flash[:board.APP_START] = bytes([0x5A]) * board.APP_START
    fake.flash[board.APP_START:board.MARKER_ADDR] = bytes([0x33]) * board.APP_MAX_SIZE
    fake.flash[board.MARKER_ADDR:board.MARKER_ADDR + 4] = board.MARKER
    return fake


def test_two_image_update_writes_only_the_application_image():
    fake = two_image_board()
    ok, message = run_update(fake)
    assert ok and fake.reloaded and not fake.erased, message
    assert fake.application and fake.reloads == 1 and "But" not in message, (fake.reloads, message)
    assert fake.flash[:board.APP_START] == bytes([0x5A]) * board.APP_START, "the factory image was changed"
    application = read(APPLICATION)
    end = board.APP_START + len(application)
    assert fake.flash[board.APP_START:end] == application
    sectors = -(-len(application) // 65536)
    assert fake.sectors_erased == [board.MARKER_SECTOR] + list(range(0x13, 0x13 + sectors)), fake.sectors_erased
    assert fake.flash[end:board.APP_START + sectors * 65536] == b"\xff" * (board.APP_START + sectors * 65536 - end)
    assert marker(fake) == board.MARKER and fake.marker_written_at > fake.last_app_write_at


def test_two_image_update_from_the_backup_firmware():
    """The board runs its factory image (its main firmware didn't start): the update is the same."""
    fake = two_image_board()
    fake.application, fake.reason = False, 8
    assert board.boot_status(fake).application_failed
    ok, message = run_update(fake)
    assert ok and fake.reloaded and not fake.erased, message
    assert marker(fake) == board.MARKER
    assert fake.application and fake.reloads == 1, fake.reloads


def test_connection_restarts_main_firmware_with_watchdog():
    """A board found running its main firmware with the FPGA's watchdog on (after the update from firmware with one
    image, by software that didn't restart it) is restarted when the software connects, before its setup."""
    fake = two_image_board()
    fake.watchdog_on = True
    assert board.boot_status(fake).watchdog_on and "watchdog on" in board.boot_status(fake).describe()
    controller = HardwareController.__new__(HardwareController)
    real_sleep = board.time.sleep
    board.time.sleep = fake.wait
    try:
        status, waited = HardwareController.read_boot_status(controller, 0, fake)
    finally:
        board.time.sleep = real_sleep
    assert waited and fake.reloads == 1 and fake.application and not fake.watchdog_on
    assert status.application and not status.watchdog_on and status.mode == 1


def test_main_firmware_that_does_not_start_after_the_update():
    """The flash is right, but the main firmware doesn't load after the reload: one more try, then the update says
    so (the board runs its backup firmware)."""
    fake = two_image_board(app_fails=True)
    ok, message = run_update(fake)
    assert ok and fake.reloads == 2 and not fake.application, (fake.reloads, message)
    assert "But the board runs its backup firmware" in message and "CRC" in message, message


def test_two_image_failures_leave_the_backup():
    """A failed update of the application image leaves the marker erased (so the board starts its factory image, which
    is untouched), and says that the board can start its backup firmware."""
    for faults, words in ((dict(corrupt_at=board.APP_START + 77777), ("byte 77777", "backup firmware")),
                          (dict(dead_after=board.APP_START + 204800), ("no longer answers", "backup firmware")),
                          (dict(fail_writes=AlwaysContains(board.APP_START + 5000)), ("byte 5000", "try the update again"))):
        fake = two_image_board(**{k: v for k, v in faults.items() if k != "fail_writes"})
        fake.fail_writes = faults.get("fail_writes", fake.fail_writes)  # (kept as it is: see AlwaysContains)
        ok, message = run_update(fake)
        assert not ok and not fake.reloaded, message
        assert all(w in message for w in words), message
        assert marker(fake) == b"\xff" * 4 and fake.flash[:board.APP_START] == bytes([0x5A]) * board.APP_START


def test_failure_after_the_factory_image_is_written():
    """Firmware with one image: once the factory image is written and checked, a failure says the board can start
    its backup firmware."""
    fake = FakeBoard(corrupt_at=board.APP_START + 1000)
    ok, message = run_update(fake)
    assert not ok and not fake.reloaded, message
    assert "byte 1000" in message and "backup firmware" in message, message
    assert fake.flash[:firmware_size()] == read(FIRMWARE) and marker(fake) == b"\xff" * 4


def test_two_image_verify():
    fake = two_image_board()
    ok, message = run_update(fake)
    assert ok, message
    ok, message = run_update(fake, verify_only=True)
    assert ok, message
    fake.flash[board.MARKER_ADDR] = 0xFF
    ok, message = run_update(fake, verify_only=True)
    assert not ok and "marker" in message, message
    ok, message = run_update(two_image_board(), verify_only=True)  # (an older application image)
    assert not ok and message.startswith("Verification failed"), message


def test_boot_status_descriptions():
    """What a board's boot status says, for the cases the software tells apart."""
    def status(**kw):
        fake = two_image_board()
        for k, v in kw.items():
            setattr(fake, k, v)
        return board.boot_status(fake)
    assert not board.BootStatus(0).two_images
    assert "main firmware" in status().describe() and not status().application_failed
    s = status(application=False, reason=8)
    assert s.application_failed and "CRC" in s.describe(), s.describe()
    s = status(application=False, reason=0x10)
    assert not s.application_failed and "button" in s.describe(), s.describe()
    fake = two_image_board()
    fake.application = False
    fake.flash[board.MARKER_ADDR] = 0xFF
    s = board.boot_status(fake)
    assert s.application_failed and "no main firmware" in s.describe(), s.describe()
    # the FPGA didn't take the start settings (as the remote update block reads them back): not a missing image
    s = board.BootStatus(0xE8000000 | 1 << 21 | 1 << 15 | 0x0000)
    assert s.refused and s.readback_watchdog and s.readback_address == 0, vars(s)
    assert not s.application_failed and "didn't take" in s.describe() and "0x0" in s.describe(), s.describe()
    s = board.BootStatus(0xE8000000 | 0x1300)  # (a factory image that read back the right settings)
    assert not s.refused and s.readback_address == board.APP_START and not s.readback_watchdog
    # words a board answered: the main firmware as the factory image starts it, and with the watchdog on
    s = board.BootStatus(0xF8400000)
    assert s.application and s.mode == 1 and not s.watchdog_on and s.describe() == "runs its main firmware (and has a backup)"
    s = board.BootStatus(0xF8C00000)
    assert s.application and s.mode == 3 and s.watchdog_on and "watchdog on" in s.describe(), s.describe()
    assert not s.application_failed


def test_failed_write_is_retried():
    fake = FakeBoard(fail_writes=[5000, 300000])
    ok, message = run_update(fake)
    assert ok and fake.reloaded, message
    fake = two_image_board(fail_writes=[board.APP_START + 5000, board.APP_START + 300000, board.MARKER_ADDR + 2])
    ok, message = run_update(fake)
    assert ok and fake.reloaded and marker(fake) == board.MARKER, message


def test_short_send_is_retried():
    fake = FakeBoard(short_send_at=123456)
    ok, message = run_update(fake)
    assert ok and fake.reloaded, message
    assert fake.clkswitch == 0
    fake = two_image_board(short_send_at=board.APP_START + 123456)
    ok, message = run_update(fake)
    assert ok and fake.reloaded and fake.clkswitch == 0, message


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
