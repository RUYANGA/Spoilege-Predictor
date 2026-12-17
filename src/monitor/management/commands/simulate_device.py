"""
Pretend to be the ESP32: post a reading for every active batch to the API,
over HTTP, exactly like the real firmware does. Run it in a second terminal
while `runserver` is running and watch the dashboard update.

    python manage.py simulate_device                    # every 5 s to http://127.0.0.1:8000
    python manage.py simulate_device --interval 60      # real ESP32 pace (1 per minute)
    python manage.py simulate_device --url http://192.168.1.50:8000/api/readings/
"""
import json
import time
import urllib.error
import urllib.request

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from monitor.models import Batch
from monitor.simulation import VirtualBox


class Command(BaseCommand):
    help = "Simulate the ESP32 storage box by posting readings to the API."

    def add_arguments(self, parser):
        parser.add_argument("--url", default="http://127.0.0.1:8000/api/readings/")
        parser.add_argument("--interval", type=float, default=5.0, help="Seconds between posts.")
        parser.add_argument("--count", type=int, default=0, help="Stop after N rounds (0 = forever).")

    def handle(self, *args, **opts):
        boxes = {}
        rounds = 0
        self.stdout.write(self.style.SUCCESS(f"Simulating ESP32 → {opts['url']}  (Ctrl+C to stop)"))
        try:
            while True:
                batches = list(Batch.objects.filter(status=Batch.Status.ACTIVE))
                if not batches:
                    self.stdout.write("No active batches. Add one on the Batches page, or run seed_demo.")
                for b in batches:
                    box = boxes.get(b.id) or VirtualBox(b.code, b.produce, b.stored_at, b.initial_weight_g or 2000)
                    boxes[b.id] = box
                    payload = box.reading_at(timezone.now(), step_minutes=opts["interval"] / 60)
                    self._post(opts["url"], payload)
                rounds += 1
                if opts["count"] and rounds >= opts["count"]:
                    break
                time.sleep(opts["interval"])
        except KeyboardInterrupt:
            self.stdout.write("\nSimulator stopped.")

    def _post(self, url, payload):
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode(), method="POST",
            headers={"Content-Type": "application/json", "X-API-KEY": settings.DEVICE_API_KEY},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                res = json.loads(resp.read())["results"][0]
                self.stdout.write(
                    f"{timezone.localtime():%H:%M:%S}  batch {payload['batch_id']:<4} "
                    f"{payload['temp_c']:>5}°C  {payload['humidity']:>5}%  gas {payload['gas_index']:<5} "
                    f"loss {payload['weight_loss_pct']:>5}%  "
                    f"→ {res['days_left']} days left ({res['state']})"
                )
        except urllib.error.URLError as exc:
            self.stdout.write(self.style.ERROR(f"Cannot reach {url}: {exc}. Is runserver running?"))
