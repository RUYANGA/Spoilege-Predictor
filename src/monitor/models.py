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


# A starting weight below this is an empty tray or noise, not produce (the firmware uses the same limit).
MIN_START_G = 20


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

    @property
    def start_weight_g(self):
        """The starting weight (W0), or None when it is not set or cannot be real."""
        w0 = self.initial_weight_g
        return w0 if w0 is not None and w0 >= MIN_START_G else None

    @property
    def is_receiving(self):
        """The box is sending readings for this batch right now (same 3 minutes as "online")."""
        return self.is_active and self.readings.filter(ts__gte=timezone.now() - timedelta(minutes=3)).exists()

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
    door_open = models.BooleanField(null=True, blank=True, help_text="Lid state at this moment (MC-38), if fitted.")

    class Meta:
        ordering = ["ts"]
        indexes = [models.Index(fields=["batch", "ts"]), models.Index(fields=["device", "ts"])]

    @property
    def weight_loss_g(self):
        """Grams lost since the starting weight; None when a weight is missing or the tray is empty."""
        w0 = self.batch.start_weight_g
        return None if self.weight_g is None or self.tray_empty or w0 is None else round(w0 - self.weight_g, 1)

    @property
    def tray_empty(self):
        """Nothing on the scale: the produce was taken off, it did not lose all its weight."""
        return self.weight_g is not None and self.weight_g < MIN_START_G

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


class Sensor(models.Model):
    """One physical sensor channel, e.g. the temperature part of the DHT22 in box-01.

    Every record the box sends names each channel by this unique id (e.g. "box-01/dht22-t").
    The correction from the last reference calibration is applied as:
        calibrated = gain x converted + offset
    """

    class Kind(models.TextChoices):
        TEMPERATURE = "temperature", "Temperature"
        HUMIDITY = "humidity", "Humidity"
        GAS = "gas", "Gas"
        WEIGHT = "weight", "Weight"
        DOOR = "door", "Lid / door"
        OTHER = "other", "Other"

    sensor_id = models.CharField(max_length=60, unique=True)
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="sensors")
    kind = models.CharField(max_length=20, choices=Kind.choices)
    model = models.CharField(max_length=60)
    quantity = models.CharField(max_length=60)
    unit = models.CharField(max_length=30)
    raw_unit = models.CharField(max_length=60)
    gain = models.FloatField(default=1.0)
    offset = models.FloatField(default=0.0)
    reference = models.CharField(max_length=160, blank=True, help_text="Reference used for the last calibration.")
    # Scale calibration done on the server from raw counts (when the board itself is not calibrated):
    #   grams = (raw - raw_tare) / raw_scale
    raw_tare = models.FloatField(null=True, blank=True, help_text="Raw counts with the empty tray.")
    raw_scale = models.FloatField(null=True, blank=True, help_text="Raw counts per gram.")
    calibrated_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["device__device_id", "sensor_id"]

    def __str__(self):
        return self.sensor_id

    def correct(self, value):
        return None if value is None else self.gain * value + self.offset

    @property
    def is_calibrated(self):
        return self.calibrated_at is not None


class Measurement(models.Model):
    """One sensor's value inside one record. All measurements of a record share the record's timestamp."""

    reading = models.ForeignKey(Reading, on_delete=models.CASCADE, related_name="measurements")
    sensor = models.ForeignKey(Sensor, on_delete=models.CASCADE, related_name="measurements")
    raw = models.FloatField(null=True, help_text="As sent by the board: ADC counts, HX711 counts, DHT22 data word.")
    value = models.FloatField(null=True, help_text="Converted to engineering units with the formula.")
    calibrated = models.FloatField(null=True, help_text="After the reference correction (gain, offset).")
    detail = models.JSONField(default=dict, blank=True, help_text="Intermediate steps, e.g. volts and Rs for the MQ-135.")

    class Meta:
        indexes = [models.Index(fields=["sensor", "reading"])]

    def __str__(self):
        return f"{self.sensor_id} = {self.calibrated}"


class Calibration(models.Model):
    """A comparison of one sensor against a known reference, kept as history."""

    sensor = models.ForeignKey(Sensor, on_delete=models.CASCADE, related_name="calibrations")
    created_at = models.DateTimeField(default=timezone.now)
    created_by = models.CharField(max_length=150, blank=True)
    reference_name = models.CharField(max_length=160, help_text="Reference instrument or standard used.")
    reference_1 = models.FloatField()
    reading_1 = models.FloatField()
    reference_2 = models.FloatField(null=True, blank=True)
    reading_2 = models.FloatField(null=True, blank=True)
    gain = models.FloatField()
    offset = models.FloatField()
    note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def method(self):
        return "Two-point" if self.reference_2 is not None else "One-point (offset)"
