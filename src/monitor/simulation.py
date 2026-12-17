"""
A virtual storage box: produces the same readings the ESP32 would send,
following how real produce ages (gas rises, weight drops, day/night temperature).
Used by `seed_demo` (history) and `simulate_device` (live posting to the API).
"""
import math
import random

from django.utils import timezone

from .models import SHELF_LIFE_DAYS


def spoil_days_for(code, produce):
    """Each batch gets its own (hidden) real shelf life, like real produce."""
    rnd = random.Random(f"{code}-{produce}")
    return SHELF_LIFE_DAYS.get(produce, 7) * rnd.uniform(0.68, 0.92)


class VirtualBox:
    def __init__(self, code, produce, stored_at, initial_weight=2000.0, seed=None):
        self.code = code
        self.produce = produce
        self.stored_at = stored_at
        self.initial_weight = initial_weight
        self.spoil_days = spoil_days_for(code, produce)
        self.rnd = random.Random(seed if seed is not None else hash((code, produce)))
        self.lid_open_until = None
        self.openings_hour = []  # timestamps of recent openings

    def reading_at(self, ts, step_minutes=1):
        r = self.rnd
        t_days = max((ts - self.stored_at).total_seconds() / 86400, 0)
        p = t_days / self.spoil_days                      # 0 = fresh, 1 = spoiled
        hour = timezone.localtime(ts).hour + timezone.localtime(ts).minute / 60

        # Air: warmest mid-afternoon, coolest before dawn
        temp = 23.0 + 3.0 * math.sin((hour - 9) / 24 * 2 * math.pi) + r.gauss(0, 0.25)
        hum = 77 + 5 * math.sin((hour - 3) / 24 * 2 * math.pi) + 5 * min(p, 1.2) + r.gauss(0, 0.8)

        # Lid: opened sometimes during market hours
        openings = open_seconds = 0
        if 7 <= hour <= 19 and r.random() < 0.012 * step_minutes:
            openings = 1
            open_seconds = r.randint(15, 120)
            self.openings_hour.append(ts)
        self.openings_hour = [o for o in self.openings_hour if (ts - o).total_seconds() < 3600]
        door_class = "Opened often" if len(self.openings_hour) > 5 else "Closed"

        # Produce ageing: gas index and weight loss accelerate over time
        heat = 1 + max(temp - 25, 0) * 0.04
        gas = 1 + 0.15 * p + 1.2 * (p ** 2.2) * heat + r.gauss(0, 0.015)
        if openings:
            gas -= 0.03      # fresh air in
        loss = max(5.4 * (p ** 1.25) + r.gauss(0, 0.03), 0)
        weight = self.initial_weight * (1 - loss / 100)

        return {
            "device_id": "box-01",
            "batch_id": self.code,
            "produce": self.produce,
            "temp_c": round(temp, 1),
            "humidity": round(min(max(hum, 40), 99), 1),
            "gas_index": round(max(gas, 0.9), 2),
            "weight_g": round(weight),
            "weight_loss_pct": round(loss, 2),
            "openings": openings,
            "open_seconds": open_seconds,
            "door_class": door_class,
        }
