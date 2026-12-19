"""
Provides high-level functions for configuring the Haasoscope Pro hardware,
including the ADC, PLL synthesizer, amplifiers, and other peripherals.

This module acts as the primary hardware abstraction layer, using lower-level
modules like `spi.py` to execute commands.
"""

import time
import math
from typing import Union
from numpy import byte

# Import dependencies
from spi import spicommand, spicommand2, set_spi_mode
from utils import reverse_bits, inttobytes, getbit, binprint
from adf435x_core import calculate_regs, make_regs, DeviceType, FeedbackSelect, BandSelectClockMode, PDPolarity, ClkDivMode, MuxOut, LDPinMode

def auxoutselector(usb, val: int, doprint: bool = False):
    """Selects the signal to route to the auxiliary SMA output."""
    usb.send(bytes([2, 10, val, 0, 99, 99, 99, 99]))
    res = usb.recv(4)
    if doprint:
        print(f"auxoutselector now {val}, was {res[0]}")

def clkout_ena(usb, board, en: bool, doprint: bool = True):
    """Enables or disables the LVDS clock output for daisy-chaining boards."""
    usb.send(bytes([2, 9, int(en), 0, 99, 99, 99, 99]))
    res = usb.recv(4)
    if doprint:
        print(f"Clock out on board {board} now {bool(en)}, was {bool(res[0]) if res else 'unknown (no answer)'}")

class FlashError(Exception):
    """A flash erase, write or read that went wrong. The board keeps running the firmware it has (until it's powered
    off), so the operation can be tried again."""


FLASH_WRITE_REPLY = bytes([200, 0, 0, 0])  # the reply to each flash write
FLASH_ERASE_REPLY = bytes([222, 0, 0, 0])  # the reply to the bulk erase
# Firmware 33 also replies 201 to a write (223 to an erase) whose padding is wrong, which it doesn't do, and EE0000EE
# to a flash command that the flash controller didn't finish, after which it resets the flash controller.


# Two firmware images (firmware with the two-image boot: see "Two firmware images" in command_processor.v). The factory
# image, from flash address 0, is written only when updating from firmware that doesn't have two images (and when the
# flash is bulk erased); at power-up it starts the application image, from APP_START, if the marker after it is there.
# A firmware update then erases the marker, rewrites the application image and checks it, and writes the marker last:
# if that's interrupted, the board starts the factory image (its backup firmware) and can be updated again.
FIRMWARE_FILE = "coincidence_auto.rpd"                # the factory image: the uncompressed configuration
APPLICATION_FILE = "coincidence_compressed_auto.rpd"  # the application image: the same, compressed
APP_START = 0x130000           # the application image's flash address
FLASH_SECTOR = 65536           # bytes in a sector of the EPCS16 (32 of them)
APP_FIRST_SECTOR = APP_START // FLASH_SECTOR  # 0x13
MARKER_SECTOR = 0x1F           # the last sector, which holds only the marker
MARKER_ADDR = MARKER_SECTOR * FLASH_SECTOR
APP_MAX_SIZE = MARKER_ADDR - APP_START  # 786432 bytes
MARKER = bytes([0xA5, 0x5A, 0xC3, 0x3C])  # (the same with the bits reversed, as reverse_bits does)
FLASH_SECTOR_ERASE_REPLY = bytes([224, 0, 0, 0])  # 225: refused (a sector of the factory image, or garbled)


class BootStatus:
    """A board's answer to command 2,24: which firmware image runs, and why. Firmware without two images answers 0
    (two_images is then False)."""
    REASONS = ((0x02, "its watchdog ran out"), (0x04, "it couldn't be loaded"), (0x08, "its data is damaged (CRC error)"))

    def __init__(self, word: int):
        self.word = word
        self.two_images = bool(word >> 31 & 1)
        self.known = bool(word >> 30 & 1)        # read from the FPGA's remote update block
        self.ok = bool(word >> 29 & 1)           # (it answered)
        self.application = bool(word >> 28 & 1)  # the application image runs (else the factory image)
        self.marker = bool(word >> 27 & 1)       # the application image is complete
        self.stay = bool(word >> 26 & 1)         # asked to stay in the factory image (2,24,1)
        self.pending = bool(word >> 25 & 1)      # the factory image starts the application image in a moment
        self.factory_writable = bool(word >> 24 & 1)  # (after a bulk erase)
        self.mode = word >> 22 & 3               # the FPGA's: 0 factory image, 1 application image, 3 application
        # image with the FPGA's watchdog on (see watchdog_on)
        self.refused = bool(word >> 21 & 1)      # the FPGA didn't take the application image's start settings, so
        # the factory image didn't start it (and won't until the next power-up); what it read back:
        self.readback_watchdog = bool(word >> 15 & 1)  # (must be off)
        self.readback_address = (word & 0x7FFF) << 8   # (must be APP_START)
        self.reason = word >> 16 & 0x1F          # why the factory image was started: bit 0 reloaded (2,19), 1
        # watchdog, 2 nSTATUS (no or bad application image), 3 CRC error, 4 the nCONFIG button or JTAG; 0 power-up

    @property
    def watchdog_on(self) -> bool:
        """The application image runs, but with the FPGA's watchdog on: the FPGA then restarts the factory image within
        seconds, which stays in it (reason 2). The factory image always turns the watchdog off when it starts the
        application image; the FPGA turns it on when firmware with one image loads the new firmware, after the update
        from such firmware. A reload (2,19) starts the application image again, through the factory image."""
        return self.two_images and self.application and self.mode == 3

    @property
    def application_failed(self) -> bool:
        """The factory image runs because the application image is missing or didn't start (installing the firmware
        again may help; not if the FPGA refused the start settings)."""
        return (self.two_images and self.known and self.ok and not self.application and not self.pending
                and not self.stay and not self.refused and (not self.marker or bool(self.reason & 0x0E)))

    def describe(self) -> str:
        if not self.two_images:
            return "has firmware with one image (no backup)"
        if not self.known or not self.ok:
            return "runs firmware with a backup, but which of its images runs is unknown (no answer from the FPGA)"
        if self.watchdog_on:
            return ("runs its main firmware, but with its FPGA's watchdog on, which restarts its backup firmware in a "
                    "few seconds (it has to be restarted once)")
        if self.application:
            return "runs its main firmware (and has a backup)"
        if self.refused:
            return (f"runs its backup firmware: its FPGA didn't take the main firmware's start settings (read back: "
                    f"address {self.readback_address:#x}, watchdog {'on' if self.readback_watchdog else 'off'}), so "
                    f"the main firmware wasn't started")
        if self.pending:
            return "runs its backup firmware, and starts its main firmware in a moment"
        if self.stay:
            return "runs its backup firmware, as asked"
        if not self.marker:
            return "runs its backup firmware: no main firmware is installed (a firmware update didn't finish?)"
        failed = [text for bit, text in self.REASONS if self.reason & bit]
        if failed:
            return f"runs its backup firmware: its main firmware didn't start ({', '.join(failed)})"
        if self.reason & 0x10:
            return "runs its backup firmware: it was restarted with its button, or loaded over JTAG"
        return f"runs its backup firmware (start reason {self.reason})"


def boot_status(usb, stay: bool = False) -> BootStatus:
    """Command 2,24: the board's boot status (see BootStatus). With stay, a board running its factory image stays in it
    (doesn't start the application image after a reload). Raises FlashError if the board doesn't answer."""
    usb.send(bytes([2, 24, int(stay), 0, 100, 100, 100, 100]))
    res = usb.recv(4)
    if len(res) < 4:
        raise FlashError("the board didn't answer its boot status")
    return BootStatus(int.from_bytes(res, "little"))


def flash_sector_erase(usb, sector: int):
    """Erases a 64 kB sector of the flash (firmware with two images; only the sectors from APP_FIRST_SECTOR on). Raises
    FlashError if the board doesn't confirm it. The erase then takes up to 3 s: see flash_wait."""
    usb.send(bytes([18, sector, 0, 0, 99, 100, 101, 102]))
    res = usb.recv(4)
    if res != FLASH_SECTOR_ERASE_REPLY:
        raise FlashError(f"the board's reply to the erase of flash sector {sector:#x} was {res.hex() or 'nothing'}")


def flash_wait(usb, timeout: float, what: str = "erasing", progress=None):
    """Waits until the flash isn't busy, calling progress() every 0.1 s meanwhile. Raises FlashError after timeout
    seconds."""
    start = time.time()
    while flash_busy(usb) > 0:
        if time.time() - start > timeout:
            raise FlashError(f"the flash was still busy {what} after {timeout} s")
        time.sleep(.1)
        if progress:
            progress()


def flash_erase(usb, doprint: bool = False):
    """Sends the command to bulk erase the configuration flash. Raises FlashError if the board doesn't confirm it."""
    usb.send(bytes([17, 0, 0, 0, 99, 100, 101, 102]))
    res = usb.recv(4)
    if doprint:
        print(f"bulk erase got {res.hex()}")
    if res != FLASH_ERASE_REPLY:
        raise FlashError(f"the board's reply to the erase command was {res.hex() or 'nothing'}")

def flash_busy(usb, doprint: bool = False) -> int:
    """Checks the busy status of the configuration flash. Raises FlashError if the board doesn't answer."""
    usb.send(bytes([14, 13, 0, 0, 99, 99, 99, 99]))
    res = usb.recv(4)
    if doprint:
        print(f"flash busy got {res.hex()}")
    if len(res) < 4:
        raise FlashError("the board didn't answer whether the flash is busy")
    return res[0]

def flash_resync(usb):
    """After a flash command went wrong: waits until the board has dropped any partly received command (firmware
    32.3 and later do after 0.5 s), throws away whatever replies are still coming, and checks that the board answers
    again. Returns True if it does."""
    time.sleep(0.7)
    old_timeout = getattr(usb, "_recv_timeout", 1000)
    usb.set_recv_timeout(250)
    try:
        for _ in range(100):  # (garbled commands can start a long readout)
            if not usb.recv(65536):
                break
        usb.send(bytes([2, 0, 100, 100, 100, 100, 100, 100]))  # the firmware version
        res = usb.recv(4)
    finally:
        usb.set_recv_timeout(old_timeout)
    return len(res) == 4 and 0 < int.from_bytes(res, "little") < 1000000

def reload_firmware(usb):
    """Commands the FPGA to reload its configuration from the flash memory."""
    print("New firmware is being loaded into the FPGA")
    usb.send(bytes([2, 19, 1, 0, 100, 100, 100, 100]))
    usb.recv(4)


def flash_write(usb, byte3: int, byte2: int, byte1: int, value_to_write: int, do_receive: bool = True):
    """
    Writes a single byte to a specific 24-bit address in the flash memory.

    Args:
        usb: The USB device handle.
        byte3 (int): The most significant byte of the address.
        byte2 (int): The middle byte of the address.
        byte1 (int): The least significant byte of the address.
        value_to_write (int): The 8-bit value to write.
        do_receive (bool): If True, waits for a response from the device.
    """
    # The hardware requires the data byte's bits to be reversed.
    reversed_value = reverse_bits(value_to_write)
    usb.send(bytes([16, byte3, byte2, byte1, reversed_value, 100, 101, 102]))
    if do_receive:
        res = usb.recv(4)
        print(f"Flash write response: {res[0]}")


def flash_writeall_from_file(usb, filename: str, do_write: bool = True, progress_callback=None, address: int = 0) -> bytes:
    """
    Reads a binary file and writes its entire contents to the flash memory.

    Args:
        usb: The USB device handle.
        filename (str): The path to the binary file (e.g., firmware.rpd).
        do_write (bool): If False, reads the file but does not write to the device.
        progress_callback: Optional callback function(current, total) to report progress.
        address (int): The flash address of the file's first byte.

    Returns:
        The byte contents of the file that was read.

    Raises:
        FlashError: if a batch of writes still fails after FLASH_WRITE_ATTEMPTS tries. The board is then resynced and
            answering, and still runs its old firmware (until it's powered off), so the update can be tried again.
    """
    with open(filename, 'rb') as f:
        all_bytes = f.read()
        print(f"Opened {filename} with length {len(all_bytes)} bytes.")
        if do_write:
            flash_write_bytes(usb, all_bytes, address, progress_callback)
    return all_bytes


def flash_write_bytes(usb, all_bytes: bytes, address: int = 0, progress_callback=None):
    """Writes all_bytes to the flash from address on, in batches, each tried up to FLASH_WRITE_ATTEMPTS times.

    Raises:
        FlashError: if a batch of writes still fails after FLASH_WRITE_ATTEMPTS tries. The board is then resynced and
            answering, and still runs its old firmware (until it's powered off), so the update can be tried again.
    """
    for start in range(0, len(all_bytes), FLASH_WRITE_BATCH):
        count = min(FLASH_WRITE_BATCH, len(all_bytes) - start)
        for attempt in range(1, FLASH_WRITE_ATTEMPTS + 1):
            problem = _flash_write_batch(usb, all_bytes, start, count, address)
            if problem is None:
                break
            print(f"Writing flash bytes {start}-{start + count - 1} failed (try {attempt}): {problem}")
            # Rewriting the same bytes is fine for the flash. (The firmware never writes a garbled command.)
            if not flash_resync(usb):
                raise FlashError(f"{problem}, and then the board stopped answering")
        else:
            raise FlashError(problem)
        if (start + count) % (FLASH_WRITE_BATCH * 50) == 0:
            print(f"Wrote byte {start + count} / {len(all_bytes)}")
            if progress_callback:
                progress_callback(start + count, len(all_bytes))
    print(f"Finished writing {len(all_bytes)} bytes.")
    if progress_callback:
        progress_callback(len(all_bytes), len(all_bytes))


FLASH_WRITE_BATCH = 1024  # flash writes sent before their replies are read
FLASH_WRITE_ATTEMPTS = 3

def _flash_write_batch(usb, all_bytes: bytes, start: int, count: int, address: int = 0):
    """Writes all_bytes[start:start + count] to the flash at address + start, and checks that the board confirmed every
    byte. Returns None if it did, else what went wrong (with byte numbers in all_bytes). Stops sending at the first
    short send, so that the board doesn't get commands out of step."""
    for i in range(start, start + count):
        a = address + i
        command = bytes([16, a // 65536, (a // 256) % 256, a % 256, reverse_bits(all_bytes[i]), 100, 101, 102])
        sent = usb.send(command)
        if sent != len(command):
            return f"only {sent} of the 8 bytes of the write of byte {i} were sent"
    res = usb.recv(4 * count)
    for n in range(len(res) // 4):
        if res[4 * n:4 * n + 4] != FLASH_WRITE_REPLY:
            return f"the board's reply to the write of byte {start + n} was {res[4 * n:4 * n + 4].hex()}"
    if len(res) != 4 * count:
        return f"the board confirmed only {len(res) // 4} of {count} writes starting at byte {start}"
    return None


def flash_read(usb, byte3: int, byte2: int, byte1: int, do_receive: bool = True) -> int:
    """
    Reads a single byte from a specific 24-bit address in the flash memory.

    Args:
        usb: The USB device handle.
        byte3 (int): The most significant byte of the address.
        byte2 (int): The middle byte of the address.
        byte1 (int): The least significant byte of the address.
        do_receive (bool): If True, receives and processes the response.

    Returns:
        The 8-bit value read from the flash memory.
    """
    usb.send(bytes([15, byte3, byte2, byte1, 99, 99, 99, 99]))
    if do_receive:
        res = usb.recv(4)
        if res and len(res) >= 1:
            value = reverse_bits(res[0])
            print(f"Flash read from adr {byte3:02x}{byte2:02x}{byte1:02x}: {value}")
            return value
        else:
            print("Flash read timed out.")
            return -1
    return 0


def flash_readall(usb, progress_callback=None, total_size: int = 1191788, address: int = 0) -> bytearray:
    """Reads total_size bytes of the flash memory from address on (by default the factory image). This is a slow
    operation.

    Args:
        usb: The USB device handle.
        progress_callback: Optional callback function(current, total) to report progress.

    Returns:
        The byte contents read from flash.
    """
    read_bytes = bytearray()
    block_size = 65536  # 256 * 256
    num_blocks = (total_size + block_size - 1) // block_size  # Ceiling division

    for k in range(num_blocks):
        print(f"Reading flash block {k + 1}/{num_blocks}...")
        if progress_callback:
            progress_callback(k, num_blocks)

        # Determine how many bytes to read in this specific block
        bytes_so_far = k * block_size
        bytes_remaining_in_file = total_size - bytes_so_far
        reads_this_block = min(block_size, bytes_remaining_in_file)

        # Send all read commands for the block first
        for addr_in_block in range(reads_this_block):
            a = address + bytes_so_far + addr_in_block
            flash_read(usb, a // 65536, (a // 256) % 256, a % 256, do_receive=False)

        # Receive the exact number of expected bytes for this block
        bytes_to_expect = reads_this_block * 4
        res = usb.recv(bytes_to_expect)

        if len(res) == bytes_to_expect:
            # Process the received bytes
            for byte_index in range(0, len(res), 4):
                out_byte = reverse_bits(res[byte_index])
                read_bytes.append(out_byte)
        else:
            print(f"Flash readall timeout on block {k + 1}. Expected {bytes_to_expect}, received {len(res)}.")
            break  # Stop if a read fails

    if progress_callback:
        progress_callback(num_blocks, num_blocks)
    return read_bytes


def flash_marker_ok(usb) -> bool:
    """Whether the marker after the application image (see APP_START) is in the flash."""
    return flash_readall(usb, total_size=len(MARKER), address=MARKER_ADDR) == MARKER


def flash_write_marker(usb):
    """Writes the marker after the application image (see APP_START), once that is written and checked, and reads it
    back. Raises FlashError if that doesn't work."""
    try:
        flash_write_bytes(usb, MARKER, MARKER_ADDR)
    except FlashError as e:
        raise FlashError(f"writing the marker after the firmware: {e}") from None
    if not flash_marker_ok(usb):
        raise FlashError("the marker after the firmware didn't read back right")


def adf4350(usb, freq: float, phase: Union[int, None], r_counter: int = 1,
            divided: int = FeedbackSelect.Divider, ref_doubler: bool = False,
            ref_div2: bool = True, themuxout: bool = False, quiet: bool = True):
    """
    Configures the ADF4350 PLL synthesizer for a specific frequency.

    Args:
        usb: The USB device handle.
        freq (float): The target frequency in MHz.
        phase (int | None): The desired phase value (1-4095), or None for no phase adjust.
        r_counter (int): The R-counter divider value.
        divided (int): The feedback source for the PLL (from FeedbackSelect class).
        themuxout (bool): If True, routes a debug signal to the MUXOUT pin.
        quiet (bool): If True, suppresses debug print statements.
    """
    if not quiet:
        print(f'ADF4350: Configuring for {freq:.2f} MHz')

    INT, MOD, FRAC, output_divider, band_select_clock_divider = calculate_regs(
        device_type=DeviceType.ADF4350,
        freq=freq,
        ref_freq=50.0,
        band_select_clock_mode=BandSelectClockMode.Low,
        feedback_select=divided,
        r_counter=r_counter,
        ref_doubler=ref_doubler,
        ref_div2=ref_div2,
        enable_gcd=True
    )
    if not quiet:
        print(f"ADF4350 params: INT={INT}, MOD={MOD}, FRAC={FRAC}, out_div={output_divider}")

    regs = make_regs(
        device_type=DeviceType.ADF4350,
        INT=INT, MOD=MOD, FRAC=FRAC,
        output_divider=output_divider,
        band_select_clock_divider=band_select_clock_divider,
        r_counter=r_counter,
        ref_doubler=ref_doubler,
        ref_div_2=ref_div2,
        phase_value=phase,
        mux_out=int(themuxout),  # Note: Original code uses bool as int for mux_out
        charge_pump_current=2.50,
        feedback_select=divided,
        pd_polarity=PDPolarity.Positive,
        prescaler='4/5',
        band_select_clock_mode=BandSelectClockMode.Low,
        clk_div_mode=ClkDivMode.ResyncEnable,
        clock_divider_value=1000,
        output_power=5
    )

    set_spi_mode(usb, 0)
    for r in reversed(range(len(regs))):
        if not quiet:
            print(f"ADF4350 Reg {r}: {hex(regs[r])}")
        fourbytes = inttobytes(regs[r])
        spicommand(usb, f"ADF4350 Reg {r}", fourbytes[3], fourbytes[2], fourbytes[1], False,
                   fourth=fourbytes[0], cs=3, nbyte=4)
    set_spi_mode(usb, 0)


def setupboard(usb, dopattern: int, twochannel: bool, dooverrange: bool, do1v: bool = False, tad: int = 0) -> bool:
    """
    Performs the initial configuration of the ADC and front-end amplifiers. tad is the board's ADC aperture delay
    setting (state.tad), written here while the ADC is being configured, so that reconfiguring a board (a setup load,
    a channel-mode change) keeps it.
    """
    #setfan(usb, True)
    set_spi_mode(usb, 0)

    # --- Power-up and Verification ---
    spicommand(usb, "DEVICE_CONFIG", 0x00, 0x02, 0x00, False)  # Power up ADC
    res = spicommand2(usb, "VENDOR_ID", 0x00, 0x0c, 0, 0, True)
    if res is None or res[0] != 0x51:
        print("Error: Could not read correct Vendor ID from ADC!")
        return False

    # --- ADC and LVDS Configuration ---
    spicommand(usb, "LVDS_EN", 0x02, 0x00, 0x00, False)
    spicommand(usb, "CAL_EN", 0x00, 0x61, 0x00, False)
    if twochannel:
        spicommand(usb, "LMODE", 0x02, 0x01, 0x03, False)  # Dual channel
    else:
        spicommand(usb, "LMODE", 0x02, 0x01, 0x07, False)  # Single channel
    spicommand(usb, "LVDS_SWING", 0x00, 0x48, 0x00, False)  # High swing
    spicommand(usb, "LCTRL", 0x02, 0x04, 0x0a, False)  # 2's complement
    spicommand(usb, "PAT_SEL", 0x02, 0x05, 0x02, False)  # ADC samples, not the test pattern (used during LVDS phase calibration)
    swapinputs(usb, False, insetup=True)  # Default to un-swapped inputs
    spicommand(usb, "TAD", 0x02, 0xB6, abs(tad), False)  # TAD (ADC timing), see HardwareController.set_tad

    # --- ADC Full-Scale Range ---
    if do1v:
        spicommand2(usb, "FS_RANGE A", 0x00, 0x30, 0xff, 0xff, False)  # 1V range
        spicommand2(usb, "FS_RANGE B", 0x00, 0x32, 0xff, 0xff, False)
    else:
        spicommand2(usb, "FS_RANGE A", 0x00, 0x30, 0xa0, 0x00, False)  # 800mV range
        spicommand2(usb, "FS_RANGE B", 0x00, 0x32, 0xa0, 0x00, False)

    # --- Finalization and Sync ---
    spicommand(usb, "CAL_EN", 0x00, 0x61, 0x01, False)
    spicommand(usb, "LVDS_EN", 0x02, 0x00, 0x01, False)
    spicommand(usb, "LSYNC_N", 0x02, 0x03, 0x00, False)  # Assert LSYNC
    spicommand(usb, "LSYNC_N", 0x02, 0x03, 0x01, False)  # De-assert LSYNC

    # --- Front-End Initialization ---
    set_spi_mode(usb, 1)  # Set SPI mode for DAC
    spicommand(usb, "DAC ref on", 0x38, 0xff, 0xff, False, cs=4)
    spicommand(usb, "DAC gain 1", 0x02, 0xff, 0xff, False, cs=4)
    set_spi_mode(usb, 0)  # Return to default SPI mode
    dooffset(usb, 0, 0, 1, False)
    dooffset(usb, 1, 0, 1, False)
    setgain(usb, 0, 0, False)
    setgain(usb, 1, 0, False)

    return True


def setgain(usb, chan: int, value: int, doswap: bool):
    """Sets the gain for one of the front-end variable gain amplifiers."""
    set_spi_mode(usb, 0)
    if doswap: chan = (chan + 1) % 2
    cs = 2 if chan == 0 else 1
    # 26 is 0dB gain. Value is dB, so 26-value is the register setting.
    spicommand(usb, f"Amp Gain {chan}", 0x02, 0x00, 26 - value, False, cs=cs, nbyte=2, quiet=True)


def dooffset(usb, chan: int, val: int, scaling: float, doswap: bool) -> bool:
    """Sets the DC offset for a channel via the DAC."""
    set_spi_mode(usb, 1)
    dacval = int((pow(2, 16) - 1) * (val * scaling / 2 + 500) / 1000)
    if 0 < dacval < pow(2, 16):
        if doswap: chan = (chan + 1) % 2
        dac_addr = 0x19 if chan == 0 else 0x18
        spicommand(usb, f"DAC {chan} value", dac_addr, dacval >> 8, dacval & 0xFF, False, cs=4, quiet=True)
        set_spi_mode(usb, 0)
        return True
    set_spi_mode(usb, 0)
    return False


def clockused(usb, board: int, quiet: bool) -> int:
    """Checks if the board is locked to its internal clock (0) or an external clock (1)."""
    usb.send(bytes([2, 5, 0, 0, 99, 99, 99, 99]))
    clockinfo = usb.recv(4)
    #if not quiet: print(f"Clockinfo for board {board}: {binprint(clockinfo[1])} {binprint(clockinfo[0])}")
    if getbit(clockinfo[1], 1) and not getbit(clockinfo[1], 3):
        if not quiet: print(f"Board {board} locked to external board")
        return True
    else:
        if not quiet: print(f"Board {board} locked to internal clock")
        return False


def pll_status(usb):
    """The main PLL's status: dict(locked, external (running off the clock from the board before), clkbad0 (no
    clock from its own oscillator), clkbad1 (no clock from the board before), active_external (the input it's on is
    the clock from the board before, whether that clock is there or not), clkswitch (the level of its clkswitch input,
    see release_clkswitch))."""
    usb.send(bytes([2, 5, 0, 0, 99, 99, 99, 99]))
    info = usb.recv(4)
    if len(info) < 4: return None
    bits = info[1]
    return dict(locked=bool(getbit(bits, 0)), external=bool(getbit(bits, 1)) and not getbit(bits, 3),
                clkbad0=bool(getbit(bits, 2)), clkbad1=bool(getbit(bits, 3)), active_external=bool(getbit(bits, 1)),
                clkswitch=1 - (info[0] & 1))  # (the reply starts with its inverse)


def waits_for_missing_clock(st) -> bool:
    """True if the main PLL (status st from pll_status) is stuck on the clock from the board before, which isn't
    arriving. Nothing the software sends brings it back from there (see release_clkswitch): only that clock coming
    back, or a power cycle."""
    return st is not None and st["active_external"] and st["clkbad1"] and not st["locked"]


def release_clkswitch(usb):
    """
    Puts the main PLL's clkswitch input back to 0 if it is at 1. Each clock switch command (7) toggles that input, and
    only its rising edge switches clocks, so this doesn't move the PLL.

    Held at 1, it keeps the PLL on the clock it runs on even when that clock stops. On a board running off the clock
    of the board before, when that board stops sending it (closed, reset or switched off, or the cable unplugged), the
    PLL then waits for it, unlocked, and no command brings it back: clock switches don't move it, and a PLL reset
    leaves it without any clock, and with it the command processor, so the board stops answering. Only that clock
    coming back, or a power cycle, revives it. At 0 the PLL switches to its own oscillator by itself (what
    HardwareController.check_clock_chain expects), and a PLL reset starts it on its own oscillator (what pllreset
    expects). (Measured on a v1.10 board with firmware 33, 2026-12-19.)
    """
    if hasattr(usb, "socket_addr"): return  # (a dummy board: its status reply is laid out differently)
    st = pll_status(usb)
    if st is not None and st["clkswitch"] == 1:
        usb.send(bytes([7, 0, 0, 0, 99, 99, 99, 99]))
        usb.recv(4)


def switchclock(usb, board: int, external: bool):
    """Switches the main PLL to the clock from the board before (external) or to the board's own oscillator, and
    checks the new status. Leaves the PLL's clkswitch input at 0 (see release_clkswitch)."""
    def on_it():
        st = pll_status(usb)  # (own: not on the external input, so not a PLL stuck there, see waits_for_missing_clock)
        return st is not None and (st["external"] if external else not st["active_external"])
    for i in range(4):
        # Ask for a clock switch (each toggles clkswitch: every other one switches)
        usb.send(bytes([7, 0, 0, 0, 99, 99, 99, 99]))
        usb.recv(4)
        if on_it(): break
    release_clkswitch(usb)
    return on_it()


def setchanimpedance(usb, chan: int, onemeg: bool, doswap: bool):
    """Sets the input impedance for a channel (True for 1M Ohm, False for 50 Ohm)."""
    if doswap: chan = (chan + 1) % 2
    controlbit = 0 if chan == 0 else 4
    usb.send(bytes([10, controlbit, int(onemeg), 0, 0, 0, 0, 0]))
    usb.recv(4)


def setchanacdc(usb, chan: int, ac: bool, doswap: bool):
    """Sets the input coupling for a channel (True for AC, False for DC)."""
    if doswap: chan = (chan + 1) % 2
    controlbit = 1 if chan == 0 else 5
    usb.send(bytes([10, controlbit, int(not ac), 0, 0, 0, 0, 0]))
    usb.recv(4)


def setchanatt(usb, chan: int, att: bool, doswap: bool):
    """Enables or disables the front-end attenuator/filter."""
    if doswap: chan = (chan + 1) % 2
    controlbit = 2 if chan == 0 else 6
    usb.send(bytes([10, controlbit, int(att), 0, 0, 0, 0, 0]))
    usb.recv(4)


def setsplit(usb, split: bool):
    """Enables or disables the clock splitter for oversampling."""
    usb.send(bytes([10, 7, int(split), 0, 0, 0, 0, 0]))
    usb.recv(4)


def swapinputs(usb, doswap: bool, insetup: bool = False):
    """Swaps the physical inputs for Channels A and B."""
    if not insetup:
        spicommand(usb, "LVDS_EN", 0x02, 0x00, 0x00, False)
        spicommand(usb, "CAL_EN", 0x00, 0x61, 0x00, False)

    spicommand(usb, "INPUT_MUX", 0x00, 0x60, 0x12 if doswap else 0x01, False)

    if not insetup:
        spicommand(usb, "CAL_EN", 0x00, 0x61, 0x01, False)
        spicommand(usb, "LVDS_EN", 0x02, 0x00, 0x01, False)


def boardinbits(usb) -> int:
    """Reads the raw digital input status byte from the board (e.g., for PLL lock)."""
    usb.send(bytes([2, 1, 0, 100, 100, 100, 100, 100]))
    res = usb.recv(4)
    return res[0] if res and len(res) >= 1 else 0


def setfan(usb, fanon: bool, quiet: bool = True):
    """Turns the cooling fan on or off."""
    usb.send(bytes([2, 6, int(fanon), 100, 100, 100, 100, 100]))
    res = usb.recv(4)
    if not quiet: print(f"Set fan {int(fanon)}, status was {res[0]}")

def setfanpwm(usb, fanpwm: byte, quiet: bool = True):
    """Turns the cooling fan to a given duty cycle."""
    usb.send(bytes([2, 21, fanpwm, 100, 100, 100, 100, 100]))
    res = usb.recv(4)
    if not quiet: print(f"Set fan to {fanpwm}, was {res[0]}")


def send_leds(usb, r1, g1, b1, r2, g2, b2):
    """Sends RGB values to the two front-panel LEDs."""
    rw, gw, bw = 0.3, 0.4, 0.2
    r1, g1, b1 = reverse_bits(int(r1 * rw)), reverse_bits(int(g1 * gw)), reverse_bits(int(b1 * bw))
    r2, g2, b2 = reverse_bits(int(r2 * rw)), reverse_bits(int(g2 * gw)), reverse_bits(int(b2 * bw))
    # The LED controller requires two commands to latch the value
    for _ in range(2):
        usb.send(bytes([11, 1, g1, r1, b1, g2, r2, b2]))
        usb.recv(4)
        time.sleep(.001)
        usb.send(bytes([11, 0, g1, r1, b1, g2, r2, b2]))
        usb.recv(4)
        time.sleep(.001)


def gettemps(usb) -> list[float]:
    """Reads temperatures from the ADC die and a board thermistor."""
    set_spi_mode(usb, 0)

    # Read ADC die temperature sensor
    spicommand(usb, "ADC Temp Conv", 0x00, 0x00, 0, True, cs=6, nbyte=2, quiet=True)  # Dummy
    slowdac1 = spicommand(usb, "ADC Temp Read", 0x00, 0x00, 0, True, cs=6, nbyte=2, quiet=True)
    if not slowdac1 or len(slowdac1) < 2: return [0,0]

    slowdac1_val = (256 * slowdac1[1] + slowdac1[0])
    slowdac1_mv = slowdac1_val * 3300 / pow(2, 12) / 4.0
    adc_temp = (750 - slowdac1_mv) / 1.5

    # Read board thermistor
    spicommand(usb, "Board Temp Conv", 0x08, 0x00, 0, True, cs=6, nbyte=2, quiet=True)  # Dummy
    slowdac2 = spicommand(usb, "Board Temp Read", 0x08, 0x00, 0, True, cs=6, nbyte=2, quiet=True)
    if not slowdac2 or len(slowdac2) < 2: return [0,0]

    slowdac2_mv = (256 * slowdac2[1] + slowdac2[0]) * 3300 / pow(2, 12) / 1.1
    if slowdac2_mv == 0: return [0,0]

    r_board = 10000 * (3300 / slowdac2_mv - 1)
    if r_board <= 0: return [0,0]

    # Steinhart-Hart equation for thermistor
    t0, beta = 273.15 + 25, 3380.0
    t_board = 1.0 / (1.0 / t0 - math.log(r_board / 10000.0) / beta) - 273.15 - 10

    return [adc_temp, t_board]

def cleanup(usb):
    """Powers down the board safely."""
    set_spi_mode(usb, 0)
    spicommand(usb, "DEVICE_CONFIG", 0x00, 0x02, 0x03, False) # turn off ADC
    setfan(usb, False) # turn off fan
    clkout_ena(usb, -1, False, False) # disable clock out
    send_leds(usb, 50, 35, 50, 50, 35, 50)  # set LED's back to white
