"""
Fill the database with realistic demo data so the dashboard works without hardware.

    python manage.py seed_demo            # add demo data
    python manage.py seed_demo --reset    # wipe everything first
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from monitor import services
from monitor.models import Alert, Batch, Device, Reading
from monitor.notifications import suppress_alert_emails
from monitor.simulation import VirtualBox, spoil_days_for

STEP_MIN = 5  # one stored point every 5 minutes keeps the demo database small

# code, produce, progress now (0 = fresh, 1 = spoiled), initial weight (g)
ACTIVE = [
    ("A", "tomato", 0.15, 2100),
    ("B", "tomato", 0.58, 1980),
    ("C", "banana", 0.97, 2400),
    ("D", "avocado", 0.36, 1750),
]
# finished batches give the model real spoil days to learn from
FINISHED = [
    ("T-01", "tomato", 14), ("T-02", "tomato", 10), ("B-01", "banana", 12),
    ("V-01", "avocado", 9), ("T-03", "tomato", 7), ("M-01", "mango", 11),
]


class Command(BaseCommand):
    help = "Create demo device, batches, readings and alerts."

    def add_arguments(self, parser):
        parser.add_argument("--reset", action="store_true", help="Delete all existing data first.")

    def _fill(self, batch, device, start, end, weight):
        box = VirtualBox(batch.code, batch.produce, batch.stored_at, weight, seed=batch.code)
        rows, ts = [], start
        while ts <= end:
            d = box.reading_at(ts, STEP_MIN)
            rows.append(Reading(
                batch=batch, device=device, ts=ts, temp_c=d["temp_c"], humidity=d["humidity"],
                gas_index=d["gas_index"], weight_g=d["weight_g"], weight_loss_pct=d["weight_loss_pct"],
                openings=d["openings"], open_seconds=d["open_seconds"], door_class=d["door_class"],
            ))
            ts += timedelta(minutes=STEP_MIN)
        Reading.objects.bulk_create(rows, batch_size=2000)
        return len(rows)

    @transaction.atomic
    def handle(self, *args, **opts):
        with suppress_alert_emails():  # demo alerts must not email the admins
            self._handle(**opts)

    def _handle(self, **opts):
        if opts["reset"]:
            Alert.objects.all().delete()
            Reading.objects.all().delete()
            Batch.objects.all().delete()
            Device.objects.all().delete()
            self.stdout.write("Existing data deleted.")

        now = timezone.now().replace(second=0, microsecond=0)
        device, _ = Device.objects.update_or_create(
            device_id="box-01",
            defaults={"name": "Storage box 01", "location": "Kimironko Market, Kigali",
                      "last_seen": now, "last_ip": "192.168.1.42"},
        )
        total = 0

        for code, produce, ended_days_ago in FINISHED:
            spoil = spoil_days_for(code, produce)
            spoiled_at = now - timedelta(days=ended_days_ago)
            stored_at = spoiled_at - timedelta(days=spoil)
            batch = Batch.objects.create(
                code=code, produce=produce, device=device, stored_at=stored_at, initial_weight_g=2000,
                status=Batch.Status.SPOILED, spoiled_at=spoiled_at, closed_at=spoiled_at,
                notes="Demo history batch (spoil day recorded from daily photo).",
            )
            total += self._fill(batch, device, stored_at, spoiled_at, 2000)

        for code, produce, progress, weight in ACTIVE:
            spoil = spoil_days_for(code, produce)
            stored_at = now - timedelta(days=progress * spoil)
            batch = Batch.objects.create(
                code=code, produce=produce, device=device, stored_at=stored_at, initial_weight_g=weight,
                notes="Demo batch.",
            )
            total += self._fill(batch, device, stored_at, now, weight)
            latest = batch.latest_reading()
            # alerts as they would have appeared over the last day
            for r in batch.readings.filter(ts__gte=now - timedelta(hours=24)).order_by("ts")[::36]:
                services.evaluate_alerts(batch, r)
            services.evaluate_alerts(batch, latest)

        device.records_received = total
        device.save()
        self.stdout.write(self.style.SUCCESS(
            f"Demo ready: {len(ACTIVE)} active + {len(FINISHED)} finished batches, {total:,} readings, "
            f"{Alert.objects.count()} alerts."
        ))
