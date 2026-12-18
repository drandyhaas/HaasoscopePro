# HaasoscopeProQt.py

import sys
import os
import time
import argparse
import traceback
from PyQt5.QtWidgets import QApplication
from PyQt5.QtGui import QIcon
from PyQt5.QtCore import Qt

# Import the new main window and necessary hardware functions
from main_window import MainWindow
from utils import oldbytes
from usbs import connectdevices, orderusbs, tellfirstandlast, version, connect_socket_devices, chain_wiring_warning
from usbs import ftd2xx  # (the ftd2xx package, or a stand-in if the FTDI driver isn't installed)
from board import clkout_ena
from utils import get_pwd

def make_console_output_safe():
    """
    A character the console can't encode (e.g. a check mark printed while stdout is redirected to a file on Windows,
    which then uses cp1252) would raise UnicodeEncodeError in whatever code printed it. Print a replacement instead.
    """
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")


def install_exception_hook():
    """
    An exception that escapes a Qt slot or timer callback goes to sys.excepthook; with Python's default hook, PyQt5
    would abort the application. (Importing pyqtgraph happens to install a hook that prevents that, but it prints every
    occurrence in full.) Print it and keep running, without depending on pyqtgraph for that, and print an exception
    that keeps happening (e.g. in the acquisition loop, every event) in full only once, then just count it.
    """
    counts = {}

    def hook(exc_type, exc, tb):
        if issubclass(exc_type, KeyboardInterrupt):  # Ctrl+C in the console: quit, through the normal clean-up
            sys.__excepthook__(exc_type, exc, tb)
            app = QApplication.instance()
            if app is not None: app.closeAllWindows()
            return
        frames = traceback.extract_tb(tb)
        where = (exc_type, frames[-1].filename, frames[-1].lineno) if frames else (exc_type,)
        n = counts[where] = counts.get(where, 0) + 1
        if n == 1:
            print("Unhandled exception (the program keeps running):", file=sys.stderr)
            traceback.print_exception(exc_type, exc, tb)
        elif n in (10, 100, 1000) or n % 10000 == 0:
            print(f"Unhandled exception has now happened {n} times: {exc_type.__name__}: {exc}", file=sys.stderr)

    sys.excepthook = hook


# --- Main Application Execution ---
if __name__ == '__main__':
    make_console_output_safe()
    install_exception_hook()

    # Parse command-line arguments
    parser = argparse.ArgumentParser(description='HaasoscopePro Oscilloscope Software')
    parser.add_argument('--socket', action='append', metavar='ADDRESS',
                        help='Connect to dummy server via TCP socket (format: host:port). '
                             'Can be specified multiple times for multi-board simulation. '
                             'Example: --socket localhost:9999 --socket localhost:10000')
    parser.add_argument('--max-devices', type=int, default=100, metavar='N',
                        help='Maximum number of devices to connect (default: 100); 0 to use only dummy boards '
                             '(--socket) and not look for USB boards at all')
    parser.add_argument('--testing', action='store_true',
                        help='Enable testing mode (disables dynamic status bar updates for stable screenshots)')
    parser.add_argument('--usb3', action='store_true',
                        help='Use USB3 devices (Pro Max) instead of USB2')
    args = parser.parse_args()

    print("Python version", sys.version)

    try:
        # --- Hardware Discovery and Initial Setup ---
        print("Searching for Haasoscope Pro boards...")
        if args.usb3:
            from USB_FTX232H_FT60X import USB_FTX232H_FT60X_sync245mode
            usb = USB_FTX232H_FT60X_sync245mode(device_to_open_list=(
                ('FT60X', 'Haasoscope USB3'),
                ('FT60X', 'FTDI SuperSpeed-FIFO Bridge')))
            usbs = [usb]
        elif args.max_devices > 0:
            usbs = connectdevices(100)
        else:
            usbs = []

        if usbs:
            for b in range(len(usbs)):

                # Reading version multiple times seems to be a hardware quirk to ensure a stable read
                version(usbs[b])
                version(usbs[b])
                version(usbs[b], quiet=True)
                oldbytes(usbs[b])

                # Turn on lvdsout_clk for multi-board setups
                if len(usbs)>1: # for all boards, including the "last" one, since we don't know the ordering yet
                    clkout_ena(usbs[b], b, True, False)

                # Check for special beta device serial numbers
                usbs[b].beta = 0.0  # Assign default
                index = str(usbs[b].serial).find("_v1.")
                if index > -1:
                    usbs[b].beta = float(str(usbs[b].serial)[index + 2:index + 6])
                    print(f"Board {b} is a special beta device: v{usbs[b].beta}")

        max_devices = args.max_devices
        if len(usbs)>1 and max_devices>1:
            time.sleep(0.1)  # Wait for clocks to lock after configuration
            usbs = orderusbs(usbs)

        # just use the first max_devices number of devices
        if max_devices<len(usbs): usbs = usbs[:max_devices]

        if len(usbs) > 0:
            tellfirstandlast(usbs)
            clkout_ena(usbs[len(usbs)-1], len(usbs)-1, False, False) # now can turn off clkout on the truly last board, now that we know the ordering
            wiring_warning = chain_wiring_warning(usbs)  # (shown in a dialog too, see MainWindow.warn_chain_wiring)
            if wiring_warning: print("WARNING: " + wiring_warning)

        # Try to use dummy server if requested via --socket or if no hardware found
        socket_addresses = args.socket if args.socket else None
        if socket_addresses:
            # User specified --socket argument(s), connect to those
            print(f"Connecting to socket device(s): {socket_addresses}")
            socket_usbs = connect_socket_devices(socket_addresses)
            usbs.extend(socket_usbs)
        elif len(usbs) < 1:
            # No hardware found and no --socket specified, try default dummy server
            print("No hardware found. Looking for dummy scope at localhost:9998...")
            socket_usbs = connect_socket_devices(["localhost:9998"])
            usbs.extend(socket_usbs)

    except (RuntimeError, IndexError) as e:
        print(f"An unexpected error occurred: {e}")
        sys.exit(-1)

    # The most common fix for UI scaling and grid misalignment issues
    if sys.platform.startswith('win'):
        import ctypes

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(True)
            print("Windows: Set high DPI awareness.")
        except Exception as e:
            print(f"Could not set DPI awareness on Windows: {e}")

    # noinspection PyTypeChecker
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling)
    os.environ["QT_AUTO_SCREEN_SCALE_FACTOR"] = "1"

    app = QApplication(sys.argv)
    font = app.font()
    font.setPixelSize(11)
    app.setFont(font)
    if sys.platform.startswith('win'): app.setWindowIcon(QIcon(get_pwd()+'\\icon.png'))
    else: app.setWindowIcon(QIcon(get_pwd()+'/icon.png'))

    win = None
    try:
        # MainWindow.__init__ now handles all setup. If it fails, it will
        # set the `setup_successful` flag to False.
        win = MainWindow(usbs, testing_mode=args.testing, using_usb3=args.usb3)
        win.setWindowTitle('Haasoscope Pro Qt')
        if args.testing:
            print("Testing mode enabled: Status bar dynamic updates disabled")

        if not win.setup_successful:
            print("ERROR: Initialization failed. Please check hardware and power.")
            # The window will still show, but the run button will be disabled.
        else:
            print("Initialization successful. Starting application.")

        rv = app.exec_()
        sys.exit(rv)

    except ftd2xx.DeviceError as e:
        print(f"FATAL: A hardware communication error occurred: {e}")
        print("Please ensure the device is connected and drivers are installed correctly.")
        sys.exit(-1)

    # except Exception as e:
    #     print(f"An unexpected error occurred: {e}")
    #     # Perform cleanup in case of any other crash
    #     if win:
    #         win.close()  # This will trigger the closeEvent for cleanup
    #     sys.exit(-1)
