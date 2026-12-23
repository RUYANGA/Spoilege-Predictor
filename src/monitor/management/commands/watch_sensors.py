"""
Watch the box live in the terminal: one line per reading as it reaches the database, with the
lid state highlighted and a banner each time the lid opens or closes.

It only reads the database, so it runs beside the USB reader (which owns the serial port).

    python manage.py watch_sensors              # every reading
    python manage.py watch_sensors --lid        # only show lid changes (plus a heartbeat)
"""
import time

from django.core.management.base import BaseCommand
from django.utils import timezone

from monitor.models import Measurement, Reading


def _lid(value):
    return None if value is None else ("OPEN" if value else "CLOSED")


class Command(BaseCommand):
    help = "Show the box's readings live in the terminal, with lid open/closed changes."

    def add_arguments(self, parser):
        parser.add_argument("--device", default="box-01")
        parser.add_argument("--lid", action="store_true", help="Only print lid changes.")
        parser.add_argument("--every", type=float, default=0.5, help="Seconds between database checks.")

    def handle(self, *args, **opts):
        red, green, warn = self.style.ERROR, self.style.SUCCESS, self.style.WARNING
        qs = Reading.objects.filter(device__device_id=opts["device"]).select_related("batch")
        last = qs.order_by("-id").first()
        if last is None:
            self.stdout.write(warn(f"No readings from {opts['device']} yet. Is the USB reader running?"))
        last_id = last.id if last else 0
        lid = _lid(last.door_open) if last else None

        self.stdout.write(green(f"Watching {opts['device']} (Ctrl+C to stop). The USB reader must be running."))
        if lid:
            paint = green if lid == "CLOSED" else red
            self.stdout.write("Lid is " + paint(lid) + " now. Put the magnet against the switch to test it.")
        self.stdout.write(f"{'time':8}  {'lid':6}  {'temp':>7}  {'hum':>6}  {'gas':>5}  {'weight':>16}  batch")

        quiet_since = time.monotonic()
        try:
            while True:
                new = list(qs.filter(id__gt=last_id).order_by("id"))
                for r in new:
                    last_id = r.id
                    now_lid = _lid(r.door_open)
                    if now_lid and lid and now_lid != lid:
                        paint = green if now_lid == "CLOSED" else red
                        self.stdout.write(paint(f">>> LID {now_lid} at {timezone.localtime(r.ts):%H:%M:%S}"))
                    lid = now_lid or lid
                    if opts["lid"]:
                        continue
                    w = Measurement.objects.filter(reading=r, sensor__sensor_id__endswith="/hx711").first()
                    if r.weight_g is not None:
                        weight = f"{r.weight_g:,.1f} g"
                    elif w is not None and w.raw is not None:
                        weight = f"raw {w.raw:,.0f}"
                    else:
                        weight = "—"
                    lid_txt = (now_lid or "—").ljust(6)
                    lid_txt = green(lid_txt) if now_lid == "CLOSED" else red(lid_txt) if now_lid else lid_txt
                    self.stdout.write(
                        f"{timezone.localtime(r.ts):%H:%M:%S}  {lid_txt}  {r.temp_c:5.1f} °C  {r.humidity:4.1f} %"
                        f"  {r.gas_index:5.2f}  {weight:>16}  {r.batch.code}")
                if new:
                    quiet_since = time.monotonic()
                elif time.monotonic() - quiet_since > 15:
                    self.stdout.write(warn("No new readings for 15 s. Is the USB reader running and the board plugged in?"))
                    quiet_since = time.monotonic()
                time.sleep(opts["every"])
        except KeyboardInterrupt:
            self.stdout.write("\nStopped.")
