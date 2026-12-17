from datetime import timedelta

from django.db import models
from django.utils import timezone


class Produce(models.TextChoices):
    TOMATO = "tomato", "Tomato"
    BANANA = "banana", "Banana"
    AVOCADO = "avocado", "Avocado"
    MANGO = "mango", "Mango"
    CABBAGE = "cabbage", "Cabbage"
    OTHER = "other", "Other"


# Average shelf life at room temperature (days). Used by the baseline:
# baseline days left = average shelf life - days already stored.
SHELF_LIFE_DAYS = {
    "tomato": 7,
    "banana": 6,
    "avocado": 6,
    "mango": 7,
    "cabbage": 14,
    "other": 7,
}


class Device(models.Model):
    """One ESP32 storage box."""

    device_id = models.CharField(max_length=50, unique=True)
    name = models.CharField(max_length=100, blank=True)
    location = models.CharField(max_length=120, blank=True)
    last_seen = models.DateTimeField(null=True, blank=True)
    last_ip = models.GenericIPAddressField(null=True, blank=True)
    records_received = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["device_id"]

    def __str__(self):
        return self.name or self.device_id

    @property
    def is_online(self):
        return bool(self.last_seen and timezone.now() - self.last_seen < timedelta(minutes=3))


class Batch(models.Model):
    class Status(models.TextChoices):
        ACTIVE = "active", "In storage"
        SOLD = "sold", "Sold"
        SPOILED = "spoiled", "Spoiled"

    code = models.CharField(max_length=20, help_text="Short label, e.g. A, B, T-12")
    produce = models.CharField(max_length=20, choices=Produce.choices, default=Produce.TOMATO)
    device = models.ForeignKey(Device, null=True, blank=True, on_delete=models.SET_NULL, related_name="batches")
    stored_at = models.DateTimeField(default=timezone.now)
    initial_weight_g = models.FloatField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ACTIVE)
    spoiled_at = models.DateTimeField(
        null=True, blank=True, help_text="Real spoil time, from the daily photo. This is the training label."
    )
    closed_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-stored_at"]
        verbose_name_plural = "batches"

    def __str__(self):
        return f"Batch {self.code} · {self.get_produce_display()}"

    @property
    def shelf_life_days(self):
        return SHELF_LIFE_DAYS.get(self.produce, 7)

    @property
    def days_stored(self):
        end = self.closed_at or timezone.now()
        return max((end - self.stored_at).total_seconds() / 86400, 0)

    @property
    def is_active(self):
        return self.status == self.Status.ACTIVE

    def latest_reading(self):
        return self.readings.order_by("-ts").first()


class Reading(models.Model):
    """One record per minute from the ESP32 (already converted to units on the device)."""

    batch = models.ForeignKey(Batch, on_delete=models.CASCADE, related_name="readings")
    device = models.ForeignKey(Device, null=True, blank=True, on_delete=models.SET_NULL, related_name="readings")
    ts = models.DateTimeField(db_index=True)
    temp_c = models.FloatField()
    humidity = models.FloatField()
    gas_index = models.FloatField()
    weight_g = models.FloatField(null=True, blank=True)
    weight_loss_pct = models.FloatField(default=0)
    openings = models.PositiveIntegerField(default=0)
    open_seconds = models.PositiveIntegerField(default=0)
    door_class = models.CharField(max_length=20, default="Closed")

    class Meta:
        ordering = ["ts"]
        indexes = [models.Index(fields=["batch", "ts"])]

    def __str__(self):
        return f"{self.batch.code} @ {self.ts:%Y-%m-%d %H:%M}"


class Alert(models.Model):
    class Level(models.TextChoices):
        INFO = "info", "Info"
        WARNING = "warning", "Warning"
        CRITICAL = "critical", "Critical"

    batch = models.ForeignKey(Batch, null=True, blank=True, on_delete=models.CASCADE, related_name="alerts")
    kind = models.CharField(max_length=40)
    level = models.CharField(max_length=10, choices=Level.choices, default=Level.WARNING)
    title = models.CharField(max_length=120)
    message = models.CharField(max_length=255)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    resolved = models.BooleanField(default=False)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.title
