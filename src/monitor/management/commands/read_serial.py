"""
Read the real ESP32 over USB and store its readings, no WiFi needed.

Three kinds of output are understood:

* Sensor frames (firmware/spoilage_console, every 2 s): raw values with one unique id per
  sensor. Each frame is saved as one record with one measurement per sensor, all sharing
  the record's timestamp (see monitor/sensors.py). Once frames arrive, the text blocks
  below are only shown, never saved, so nothing is stored twice.
* JSON records (firmware/spoilage_box): saved like a record posted to /api/readings/.
* The text blocks of the console firmware (no WiFi), printed every 5 s:
  "Temperature : 24.2 C", "Humidity : 70.5 %", "Gas : 0.569 V", and after t, c, n also
  "Weight : 1234.5 g", "Gas index : 1.12", "Weight lost : 0.80 %". Each block is saved as
  soon as it ends (its "Advice" line), so the dashboard follows the board in real time.
  Values out of range (garbled lines) are dropped.
  Until the board prints its own gas index (after n), it is worked out from the voltage,
  relative to the batch's first minute (fresh = 1.0). There is no door data.

Other lines the ESP32 prints (status, errors) are shown as they come.

    python manage.py read_serial                          # finds the ESP32 by itself
    python manage.py read_serial --port /dev/ttyACM0
    python manage.py read_serial --port COM5
    python manage.py read_serial --batch A --produce banana   # another batch than the last one used
    python manage.py read_serial --quiet                      # only a short line now and then

While it runs, type a command letter (t, c, n, p) and press Enter to send that command to the ESP32
(tare, calibrate with 500 g, new batch, find pins). Close the Arduino Serial Monitor first: only
one program can use the port at a time.
"""
import collections
import errno
import json
import os
import re
import statistics
import sys
import threading
import time

from django.db import OperationalError
from django.core.management.base import BaseCommand, CommandError

from monitor import services
from monitor.models import Batch, Device, Produce, Reading

# USB-serial chips used on ESP32 boards: CH340 (WEMOS D1 R32), CP210x, FTDI.
USB_UART_VIDS = {0x1A86, 0x10C4, 0x0403}

# Old firmware text lines, e.g. "Temperature : 24.2 C   (Room)". Ranges drop garbled values.
TEXT_FIELDS = {
    "temp": (re.compile(r"^Temp\w*\s*:\s*(-?\d+(?:\.\d+)?)\s*C\b"), -10, 60),
    "hum": (re.compile(r"^Humid\w*\s*:\s*(\d+(?:\.\d+)?)\s*%"), 1, 100),
    "gas_v": (re.compile(r"^Gas\s*:\s*(\d+(?:\.\d+)?)\s*V\b"), 0.02, 3.25),
    "gas_index": (re.compile(r"^Gas index\s*:\s*(\d+(?:\.\d+)?)"), 0.05, 20),
    "weight": (re.compile(r"^Weight\s*:\s*(-?\d+(?:\.\d+)?)\s*g\b"), -6000, 6000),
    "weight_raw": (re.compile(r"^Weight\s*:\s*raw\s+(-?\d+(?:\.\d+)?)"), -8_400_000, 8_400_000),
    "loss": (re.compile(r"^Weight lost\s*:\s*(-?\d+(?:\.\d+)?)\s*%"), -50, 100),
}
# Lines of the text block that are parsed or not needed: not echoed, to keep the terminal readable.
QUIET = re.compile(r"^(-{3,}|Temp|Humid|Weight|Gas|LCD|Batch state|Advice)")
GAS_VCC = 3.3                  # MQ-135 on 3.3 V, no divider (console firmware)
ADC_MAX, ADC_VREF = 4095, 3.3   # to turn the printed gas voltage back into ADC counts
RAW_WINDOW = 5                  # median of the last 5 raw weights: one spike cannot move the weight


SILENT_S = 20                   # the board prints every second, and needs up to ~12 s to start


def choose_batch(code, produce, device_id):
    """(batch code, produce) to save to. Without a code: the batch in storage whose readings are the
    newest, else the batch stored last, else a new batch A."""
    active = Batch.objects.filter(status=Batch.Status.ACTIVE)
    if code:
        batch = active.filter(code=code).first()
    else:
        last = Reading.objects.filter(batch__in=active, device__device_id=device_id).order_by("-ts").first()
        batch = last.batch if last else active.order_by("-stored_at").first()
    if batch:
        return batch.code, batch.produce
    return code or "A", produce or "tomato"


def open_port(serial, port, baud):
    """Open the port and restart the board, so every session begins with its start-up report.
    The calibration is kept in the board's flash, so a restart loses nothing."""
    conn = serial.Serial()
    conn.port, conn.baudrate, conn.timeout = port, baud, 1
    conn.dtr = conn.rts = False
    conn.open()
    reset_board(conn)
    return conn


def reset_board(conn):
    """The same as pressing the RST button: RTS pulls the ESP32's reset pin low for a moment."""
    conn.dtr = False
    conn.rts = True
    time.sleep(0.2)
    conn.rts = False


class Command(BaseCommand):
    help = "Read sensor records from the ESP32 over USB serial and store them."

    def add_arguments(self, parser):
        parser.add_argument("--port", default="auto",
                            help="Serial port, e.g. /dev/ttyUSB0 or COM3. Default: find the ESP32 automatically.")
        parser.add_argument("--baud", type=int, default=115200)
        parser.add_argument("--batch", help="Batch code to save to. Default: the batch in storage that was used last.")
        parser.add_argument("--produce", choices=Produce.values, help="Only used when --batch is new. Default: tomato.")
        parser.add_argument("--device", default="box-01")
        parser.add_argument("--quiet", action="store_true", help="Show only a short line now and then.")
        parser.add_argument("--verbose", action="store_true", help="Show every line the ESP32 prints (now the default).")
        parser.add_argument("--interval", type=int, default=0,
                            help="Seconds of text blocks averaged into one record "
                                 "(0 = save every block, about every 5 s).")

    def handle(self, *args, **opts):
        try:
            import serial
        except ImportError:
            raise CommandError("pyserial is missing. Run: pip install pyserial")

        opts["verbose"] = opts["verbose"] or not opts["quiet"]
        opts["batch"], opts["produce"] = choose_batch(opts["batch"], opts["produce"], opts["device"])
        self.opts = opts
        self.samples = {k: [] for k in TEXT_FIELDS}
        self.window_start = time.monotonic()
        self.frames = 0          # sensor frames saved in this session
        self.raw_hist = collections.deque(maxlen=RAW_WINDOW)
        self.frame_mode = False  # True once the board sends sensor frames
        self.text_blocks = 0     # text blocks seen; the first is never saved (see below)
        self.conn, port = self._open(serial, first=True)

        self.stdout.write(self.style.SUCCESS(
            f"Reading ESP32 on {port} at {opts['baud']} baud (Ctrl+C to stop). "
            "Commands: b = buzzer test, m = mute alarm, p = find sensors (then Enter)."
        ))
        self.stdout.write(self.style.SUCCESS(
            f"Saving to batch {opts['batch']} ({opts['produce']}). First readings in about 15 seconds."
        ))
        threading.Thread(target=self._forward_keyboard, daemon=True).start()

        self.last_heard = time.monotonic()
        try:
            while True:
                try:
                    raw = self.conn.readline()
                    self._check_silence(serial, raw)
                except OSError as exc:      # SerialException is an OSError; a failing USB link raises plain ones
                    self.stdout.write(self.style.WARNING(f"Lost the port ({exc}), reconnecting..."))
                    self.conn, port = self._open(serial)
                    self.last_heard = time.monotonic()
                    continue
                for line in raw.decode("utf-8", errors="replace").split("\r"):
                    line = line.strip()
                    if line:
                        self._handle_line(line)
                self._maybe_save_text_record()
        except KeyboardInterrupt:
            self.stdout.write("\nStopped.")
        finally:
            self.conn.close()

    def _check_silence(self, serial, raw):
        """Reset a board that has stopped sending, and say so instead of showing nothing."""
        now = time.monotonic()
        if raw:
            self.last_heard = now
        elif now - self.last_heard >= SILENT_S:
            self.last_heard = now
            self.stdout.write(self.style.WARNING(
                f"Nothing from the ESP32 for {SILENT_S} s: resetting it. If this repeats, the board is not starting: "
                "unplug USB, disconnect the sensors' 3.3V wire, plug USB back in and press RST."))
            try:
                reset_board(self.conn)
            except OSError as exc:      # unplugged meanwhile: handled like a lost port
                raise serial.SerialException(str(exc))

    def _handle_line(self, line):
        if not line.startswith("{"):
            for key, (pattern, low, high) in TEXT_FIELDS.items():
                m = pattern.match(line)
                if m and low <= float(m.group(1)) <= high:
                    self.samples[key].append(float(m.group(1)))
            if self.opts["verbose"] or not QUIET.match(line):
                self.stdout.write(f"  ESP32: {line}")
            if line.startswith("Advice") and not self.frame_mode:   # last line of a block
                self._maybe_save_text_record(block_end=True)
            return
        try:
            payload = json.loads(line)
            if isinstance(payload.get("sensors"), dict):
                self._save_frame(payload)
            else:
                self._save(payload)
        except (ValueError, TypeError, KeyError) as exc:
            self.stdout.write(self.style.ERROR(f"  Skipped record: {exc}  ({line[:160]})"))
        except OperationalError as exc:   # database busy for 20 s: drop this frame, keep reading
            self.stdout.write(self.style.WARNING(f"  Database busy, frame not saved ({exc}). Continuing."))

    def _save_frame(self, frame):
        self.frame_mode = True
        frame.setdefault("batch_id", self.opts["batch"])
        frame.setdefault("produce", self.opts["produce"])
        reading, _ = services.ingest_reading(frame)
        self.frames += 1
        if self.frames == 1 or self.frames % 15 == 0 or self.opts["verbose"]:
            total = Reading.objects.count()
            w = f"{reading.weight_g:.0f} g" if reading.weight_g is not None else "no weight"
            if reading.weight_loss_g is not None:
                w += f" (lost {reading.weight_loss_g:.1f} g)"
            self.stdout.write(self.style.SUCCESS(
                f"  Frame {frame.get('seq', '?')} saved · batch {reading.batch.code} · "
                f"{reading.temp_c:.1f} °C · {reading.humidity:.1f} % · gas {reading.gas_index:.2f} · {w}"
                f"   [{total:,} / 10,000 records]"
            ))

    def _maybe_save_text_record(self, block_end=False):
        """One text block -> one sensor frame (raw values + unique sensor ids), saved like the
        frames of the newer firmware. Saved at the end of a block (once --interval has passed),
        or after 60 s without a complete block, so garbled "Advice" lines don't hold values back."""
        if self.frame_mode:      # the board sends data frames: those are the records
            return
        waited = time.monotonic() - self.window_start
        if not ((block_end and waited >= self.opts["interval"]) or waited >= max(self.opts["interval"], 60)):
            return
        self.window_start = time.monotonic()
        smp = self.samples
        self.samples = {k: [] for k in TEXT_FIELDS}
        self.text_blocks += 1
        if self.text_blocks == 1:
            # A board with the data-frame firmware may print a text block before its first frame
            # (frames every 2 s, text every 5 s). Saving it would give one extra record at start-up.
            return
        if not (smp["temp"] and smp["hum"] and (smp["gas_v"] or smp["gas_index"])):
            if any(smp.values()):
                self.stdout.write(self.style.WARNING("  No record: missing temperature, humidity or gas in this block."))
            return
        med = statistics.median
        dev = self.opts["device"]
        sensors = {
            f"{dev}/dht22-t": round(med(smp["temp"]) * 10),     # back to the DHT22 data word (0.1 °C)
            f"{dev}/dht22-h": round(med(smp["hum"]) * 10),
            f"{dev}/mq135": round(med(smp["gas_v"]) / ADC_VREF * ADC_MAX, 1) if smp["gas_v"] else None,
        }
        values = {}
        if smp["weight_raw"]:
            self.raw_hist.append(med(smp["weight_raw"]))
            sensors[f"{dev}/hx711"] = med(self.raw_hist)             # spike filter
        elif smp["weight"]:
            sensors[f"{dev}/hx711"] = None
            values[f"{dev}/hx711"] = med(smp["weight"])              # grams from a calibrated board
        if smp["gas_index"]:
            values[f"{dev}/mq135"] = med(smp["gas_index"])           # the board's own index (after n)
        frame = {"device_id": dev, "batch_id": self.opts["batch"], "produce": self.opts["produce"],
                 "sensors": sensors, "values": values, "cal": {}}
        if smp["loss"]:
            frame["weight_loss_pct"] = med(smp["loss"])
        try:
            reading, _ = services.ingest_reading(frame)
        except OperationalError as exc:
            self.stdout.write(self.style.WARNING(f"  Database busy, record not saved ({exc}). Continuing."))
            return
        except (ValueError, TypeError, KeyError) as exc:
            self.stdout.write(self.style.ERROR(f"  Skipped record: {exc}"))
            return
        raw = sensors.get(f"{dev}/hx711")
        if reading.weight_g is not None:
            w = f"{reading.weight_g:.1f} g"
            if reading.weight_loss_g is not None:
                w += f" (lost {reading.weight_loss_g:.1f} g)"
        elif raw is not None:
            w = f"raw {raw:.0f} (calibrate the scale on the Sensors page)"
        else:
            w = "no weight"
        self.stdout.write(self.style.SUCCESS(
            f"  Saved batch {reading.batch.code}: {reading.temp_c:.1f} °C, {reading.humidity:.1f} %, "
            f"gas {reading.gas_index:.2f}, weight {w}"))

    def _save(self, payload):
        reading, result = services.ingest_reading(payload)
        self.stdout.write(self.style.SUCCESS(
            f"  Saved batch {reading.batch.code}: {reading.temp_c} °C, {reading.humidity} %, "
            f"gas {reading.gas_index}, loss {reading.weight_loss_pct} %"
        ))

    def _find_port(self):
        """The port named with --port, or the first USB-serial adapter that is plugged in.
        Linux renames the board (ttyUSB0 -> ttyUSB1) when it is replugged while the old
        name is still open, so the port is looked up again on every attempt."""
        if self.opts["port"] != "auto":
            return self.opts["port"]
        from serial.tools import list_ports
        ports = sorted(list_ports.comports(), key=lambda p: p.device)
        for p in ports:
            if p.vid in USB_UART_VIDS:
                return p.device
        for p in ports:
            if re.search(r"ttyUSB|ttyACM|usbserial|usbmodem|^COM\d+", p.device):
                return p.device
        return None

    def _open(self, serial, first=False):
        """Open the board's port, waiting until it is plugged in."""
        waiting = None
        while True:
            port = self._find_port()
            if port:
                try:
                    conn = open_port(serial, port, self.opts["baud"])
                    if not first:
                        self.stdout.write(self.style.SUCCESS(f"Reconnected on {port}."))
                    return conn, port
                except OSError as exc:
                    if "Permission denied" in str(exc):
                        raise CommandError(
                            f"No permission to open {port}. Run once: sudo usermod -aG dialout $USER, "
                            "then log out and back in (or start the reader with: sg dialout -c ...)."
                        )
                    if exc.errno in (errno.EIO, errno.EPROTO):
                        reason = (f"{port} is listed but the board does not answer over USB. Unplug the USB cable, wait 5 s "
                                  "and plug it in again. If this repeats, try another data cable and another USB port.")
                    else:
                        reason = f"{port} is busy or gone ({exc}). Close the Arduino Serial Monitor if it is open."
            else:
                reason = "No ESP32 found on USB. Plug it in (use a data cable, not a charge-only one)."
            if reason != waiting:          # say it once, not every 3 s
                self.stdout.write(self.style.WARNING(f"Waiting: {reason}"))
                waiting = reason
            time.sleep(3)

    def _forward_keyboard(self):
        for text in sys.stdin:
            text = text.strip()
            if text:
                try:
                    self.conn.write((text + "\n").encode())
                except Exception:
                    pass
