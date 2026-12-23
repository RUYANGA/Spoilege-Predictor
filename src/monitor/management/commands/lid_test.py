"""
Find out why the lid switch (MC-38) reads open: runs the board's 20-second lid test and says what
is wrong.

The board checks every free pin twice a second while you put the magnet on the switch and take it
off. A pin that reads LOW is connected to GND, so the test shows whether the switch ever closes,
and on which pin.

    python manage.py lid_test          (stop the USB reader first: it needs the port)
"""
import re
import time
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from .read_serial import USB_UART_VIDS

EXPECTED_PIN = 23   # D11 on the WEMOS D1 R32, as in the firmware (PIN_DOOR)


def _reader_running():
    for cmd in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            text = cmd.read_bytes().replace(b"\0", b" ").decode(errors="ignore")
        except OSError:
            continue
        if "manage.py read_serial" in text:
            return True
    return False


def _find_port():
    from serial.tools import list_ports
    ports = sorted(list_ports.comports(), key=lambda p: p.device)
    for p in ports:
        if p.vid in USB_UART_VIDS:
            return p.device
    for p in ports:
        if re.search(r"ttyUSB|ttyACM", p.device):
            return p.device
    return None


class Command(BaseCommand):
    help = "Run the board's lid-switch test and explain the result."

    def add_arguments(self, parser):
        parser.add_argument("--port", default="auto")
        parser.add_argument("--baud", type=int, default=115200)

    def handle(self, *args, **opts):
        import serial

        ok, bad, warn = self.style.SUCCESS, self.style.ERROR, self.style.WARNING
        if _reader_running():
            raise CommandError("The USB reader is running and owns the port. Press Ctrl+C in the reader's "
                               "terminal, then run this again. Start the reader again afterwards.")
        port = _find_port() if opts["port"] == "auto" else opts["port"]
        if not port:
            raise CommandError("No ESP32 found on USB. Plug it in.")
        try:
            conn = serial.Serial(port, opts["baud"], timeout=0.5)
        except serial.SerialException as exc:
            raise CommandError(f"Cannot open {port}: {exc}. Close the Arduino Serial Monitor if it is open.")

        self.stdout.write(ok(f"Connected on {port}. Waiting for the board..."))
        state = self._wait_ready(conn)
        if state == "silent":
            raise CommandError("The board sends nothing. Check the USB cable, press the board's RESET button, "
                               "and close the Arduino Serial Monitor.")

        self.stdout.write("")
        self.stdout.write(ok("NOW: put the magnet beside the switch for 3 s, take it away for 3 s, repeat "
                             "until the test ends (20 s)."))
        self.stdout.write("")
        conn.reset_input_buffer()
        conn.write(b"l\n")

        started, done, seen = False, False, set()
        end = time.monotonic() + 30
        while time.monotonic() < end and not done:
            line = conn.readline().decode("utf-8", errors="replace").strip()
            if not line:
                continue
            if line.startswith(">>"):
                self.stdout.write(f"  {line}")
            if "Lid test for" in line:
                started = True
            if "At GND now:" in line:
                seen.update(int(p) for p in re.findall(r"IO(\d+)", line))
            if "Lid test done" in line:
                done = True
        conn.close()

        self.stdout.write("")
        if not started:
            self.stdout.write(bad("RESULT: the board does not know the lid test."))
            self.stdout.write("  The firmware on the board is older than the one in the project. Upload "
                              "firmware/spoilage_console/spoilage_console.ino with Arduino IDE, then run this again.")
        elif EXPECTED_PIN in seen:
            self.stdout.write(ok(f"RESULT: the switch WORKS. It closed on IO{EXPECTED_PIN} (D11), the right pin."))
            self.stdout.write("  Mount the magnet so it sits beside the switch, under 1 cm, when the lid is shut.")
        elif seen:
            pins = ", ".join(f"IO{p}" for p in sorted(seen))
            self.stdout.write(bad(f"RESULT: the switch works but its wire is on the WRONG PIN: {pins}."))
            self.stdout.write(f"  Move that wire to D11 (IO{EXPECTED_PIN}), the 7th pin from the top of the "
                              "right row, with the USB port at the top.")
        else:
            self.stdout.write(bad("RESULT: no pin was ever connected to GND. The switch never closed."))
            self.stdout.write("  1. Test the board: put ONE plain wire from D11 straight into GND and run this "
                              "again. If it then says IO23, the board is fine.")
            self.stdout.write("  2. Then the MC-38 is faulty (broken reed inside) or its wires are not making "
                              "contact. Twist the bare ends tight, push them in firmly, or replace the switch.")
        self.stdout.write("\nStart the USB reader again: ./scripts/read_serial.sh --verbose --batch C --produce tomato")

    def _wait_ready(self, conn):
        """Some boards restart when the port opens (then wait for "Commands:"), some keep running
        (then go as soon as their normal output arrives)."""
        end, last_data = time.monotonic() + 30, None
        while time.monotonic() < end:
            line = conn.readline().decode("utf-8", errors="replace").strip()
            if "[OK]" in line or "[FAIL]" in line:
                self.stdout.write(f"  {line}")
            if "Commands:" in line:
                if "l = lid test" not in line:
                    self.stdout.write(self.style.WARNING("  The board's command list has no 'l': old firmware."))
                return "started"
            if "Looking for the sensors" in line:
                last_data = None          # it is restarting: wait for the full start-up
                end = time.monotonic() + 30
            elif line.startswith("{") or line.startswith("Temperature"):
                last_data = last_data or time.monotonic()
                if time.monotonic() - last_data > 2:
                    return "running"
        return "running" if last_data else "silent"

    def _wait_for(self, conn, text, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            line = conn.readline().decode("utf-8", errors="replace").strip()
            if line.startswith("[") or "OK" in line or "FAIL" in line:
                self.stdout.write(f"  {line}")
            if text in line:
                return True
        return False
