"""
Business logic: classification (level 1 and 2), correlation rules C1-C5,
days-left prediction and alerting. Thresholds come from the project slides.
"""
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.conf import settings
from django.db.models import Avg, Sum
from django.utils import timezone

from .models import MIN_START_G, Alert, Batch, Device, Reading
from .notifications import notify_new_alert

# ---------------- thresholds (tune after testing the real modules) ----------------
TEMP_COOL, TEMP_WARM = 15, 25            # °C
HUM_DRY, HUM_HUMID = 60, 85              # % RH
GAS_RIPENING, GAS_SPOILING = 1.3, 2.0    # gas index (R0 / Rs)
LOSS_MEDIUM, LOSS_HIGH = 2, 5            # % weight lost since storage
OPENINGS_PER_HOUR = 5
GAS_SPOIL_POINT = 2.3                    # gas index at which a batch is spoiled
LOSS_SPOIL_POINT = 5.5                   # % weight loss at which a batch is spoiled


# ---------------- level 1: each sensor ----------------
def classify_temp(t):
    return "Cool" if t < TEMP_COOL else ("Room" if t <= TEMP_WARM else "Warm")


def classify_humidity(h):
    return "Dry" if h < HUM_DRY else ("Normal" if h <= HUM_HUMID else "Humid")


def classify_gas(g):
    return "Fresh" if g < GAS_RIPENING else ("Ripening" if g <= GAS_SPOILING else "Spoiling")


def classify_loss(loss):
    return "Low" if loss < LOSS_MEDIUM else ("Medium" if loss <= LOSS_HIGH else "High")


# ---------------- level 2: whole batch ----------------
STATES = {
    "fresh": {"label": "Fresh", "action": "Keep"},
    "ripe": {"label": "Ripe", "action": "Sell first"},
    "spoiling": {"label": "Spoiling", "action": "Sell today / remove"},
}


def batch_state(gas, loss, gas_rate):
    # C1: confirmed spoilage needs gas AND weight loss together
    if (gas > GAS_SPOILING and loss > LOSS_HIGH) or gas > GAS_SPOIL_POINT:
        return "spoiling"
    if gas >= GAS_RIPENING or loss >= LOSS_MEDIUM or (gas_rate >= 0.15 and loss >= 1.5):
        return "ripe"
    return "fresh"


# ---------------- features from the time series ----------------
def compute_features(batch, latest=None):
    latest = latest or batch.latest_reading()
    if latest is None:
        return None
    qs = batch.readings.filter(ts__lte=latest.ts)   # never look into the future
    day_ago = latest.ts - timedelta(hours=24)
    past = qs.filter(ts__lte=day_ago).order_by("-ts").first() or qs.order_by("ts").first()
    span_days = max((latest.ts - past.ts).total_seconds() / 86400, 0)

    gas_rate = loss_rate = 0.0
    if span_days >= 0.125:  # at least 3 hours of history
        gas_rate = (latest.gas_index - past.gas_index) / span_days
        loss_rate = (latest.weight_loss_pct - past.weight_loss_pct) / span_days

    last24 = qs.filter(ts__gte=day_ago).aggregate(t=Avg("temp_c"), h=Avg("humidity"), o=Sum("openings"))
    openings_hour = qs.filter(ts__gte=latest.ts - timedelta(hours=1)).aggregate(o=Sum("openings"))["o"] or 0
    history_hours = (latest.ts - qs.order_by("ts").first().ts).total_seconds() / 3600

    return {
        "latest": latest,
        "day": (latest.ts - batch.stored_at).total_seconds() / 86400,
        "gas_index": latest.gas_index,
        "gas_rate": gas_rate,
        "weight_loss_pct": latest.weight_loss_pct,
        "loss_rate": loss_rate,
        "temp_mean": last24["t"] or latest.temp_c,
        "hum_mean": last24["h"] or latest.humidity,
        "openings_24h": last24["o"] or 0,
        "openings_hour": openings_hour,
        "history_hours": history_hours,
    }


def detect_rules(batch, f):
    """Correlation rules C1-C5 from the slides. Returns the ones that fire now."""
    rules = []
    if f["gas_rate"] > 0.05 and f["loss_rate"] > 0.3 and f["gas_index"] >= GAS_RIPENING:
        rules.append(("C1", "Confirmed spoilage", "Gas index and weight loss are rising together."))
    if f["temp_mean"] > TEMP_WARM and f["gas_rate"] > 0.1:
        rules.append(("C2", "Heat speeds decay", "Box is warm and gas is rising faster: fewer days left."))
    if f["hum_mean"] > HUM_HUMID and f["gas_rate"] > 0:
        rules.append(("C3", "Mould risk", "Humid for 24 h while gas is rising."))
    if f["openings_24h"] > 40:
        rules.append(("C4", "Handling", "Frequent openings cause temperature swings."))
    latest = f["latest"]
    prev = batch.readings.filter(ts__lt=latest.ts).order_by("-ts").first()
    if prev and latest.openings > 0 and latest.gas_index - prev.gas_index > 0.3 \
            and abs(latest.weight_loss_pct - prev.weight_loss_pct) < 0.2:
        rules.append(("C5", "False alarm ignored", "Gas jumped right after the lid opened, weight steady."))
    return rules


# ---------------- prediction ----------------
_MODEL = None
_MODEL_LOADED = False
FEATURE_ORDER = ["day", "temp_mean", "hum_mean", "gas_index", "gas_rate", "weight_loss_pct", "openings_24h"]


def _load_model():
    global _MODEL, _MODEL_LOADED
    if not _MODEL_LOADED:
        _MODEL_LOADED = True
        try:
            import joblib
            if settings.MODEL_PATH.exists():
                _MODEL = joblib.load(settings.MODEL_PATH)
        except Exception:
            _MODEL = None
    return _MODEL


def predict(batch, latest=None):
    f = compute_features(batch, latest)
    if f is None:
        return None
    shelf = batch.shelf_life_days
    baseline = max(shelf - f["day"], 0)

    model = _load_model()
    if model is not None:
        days = float(model.predict([[f[k] for k in FEATURE_ORDER]])[0])
        method = "Trained model"
    else:
        # Trend model: how long until gas / weight loss reach the spoil point at the current rate,
        # blended with the baseline. Replaced by the trained model once train_model has run.
        estimates = []
        if f["gas_rate"] > 0.02:
            estimates.append((GAS_SPOIL_POINT - f["gas_index"]) / f["gas_rate"])
        if f["loss_rate"] > 0.1:
            estimates.append((LOSS_SPOIL_POINT - f["weight_loss_pct"]) / f["loss_rate"])
        if estimates:
            trend = max(min(estimates), 0)
            days = 0.65 * trend + 0.35 * baseline
        else:
            days = baseline
        days = min(days, max(baseline, 0.5))   # the trend can only shorten the average shelf life
        if f["temp_mean"] > TEMP_WARM:
            days *= 0.9   # C2: heat speeds decay
        if f["hum_mean"] > HUM_HUMID:
            days *= 0.9   # C3: mould risk
        method = "Trend model"

    state = batch_state(f["gas_index"], f["weight_loss_pct"], f["gas_rate"])
    if state == "spoiling":
        days = min(days, 0.5)
    days = round(min(max(days, 0), shelf * 1.5), 1)

    if f["history_hours"] < 6:
        confidence = "Low"
    elif f["history_hours"] < 48:
        confidence = "Medium"
    else:
        confidence = "High"

    latest = f["latest"]
    return {
        "days_left": days,
        "baseline": round(baseline, 1),
        "method": method,
        "confidence": confidence,
        "state": state,
        "state_label": STATES[state]["label"],
        "action": "Sell at a discount or process today" if days <= 1 and state != "spoiling" else STATES[state]["action"],
        "rules": detect_rules(batch, f),
        "features": {k: (round(v, 3) if isinstance(v, float) else v) for k, v in f.items() if k != "latest"},
        "classes": {
            "temp": classify_temp(latest.temp_c),
            "humidity": classify_humidity(latest.humidity),
            "gas": classify_gas(latest.gas_index),
            "loss": classify_loss(latest.weight_loss_pct),
            "door": latest.door_class,
        },
    }


# ---------------- ingest from the ESP32 ----------------
def _raise_alert(batch, kind, level, title, message, now):
    recent = Alert.objects.filter(
        batch=batch, kind=kind, resolved=False, created_at__gte=now - timedelta(hours=6)
    ).exists()
    if not recent:
        alert = Alert.objects.create(batch=batch, kind=kind, level=level, title=title, message=message, created_at=now)
        notify_new_alert(alert)


LID_REPEAT = timedelta(minutes=10)   # an ESP32 restart while the lid stays open must not send a second alert


def _lid_alert(reading, box):
    """One alert per opening: sent once the lid has been open for LEFT_OPEN_S, resolved when it closes."""
    from .sensors import LEFT_OPEN_S
    kind, now = f"lid_open:{reading.device_id}", reading.ts
    waiting = Alert.objects.filter(kind=kind, resolved=False)
    if reading.door_open is False:
        waiting.update(resolved=True, resolved_at=now)
    if reading.door_class != "Left open":
        return
    message = f"{box}: the lid has been open for more than {LEFT_OPEN_S} seconds. Please close it."
    if reading.door_open is None:        # sender without a live lid state: no way to tell openings apart
        _raise_alert(None, kind, Alert.Level.WARNING, "Lid left open", message, now)
        return
    opened_at = now - timedelta(seconds=reading.open_seconds)
    if Alert.objects.filter(kind=kind, created_at__gte=opened_at).exists() \
            or waiting.filter(created_at__gte=now - LID_REPEAT).exists():
        return
    waiting.update(resolved=True, resolved_at=now)      # left over from an earlier opening
    _raise_alert(None, kind, Alert.Level.WARNING, "Lid left open", message, now)


def evaluate_alerts(batch, reading, result=None):
    result = result or predict(batch, reading)
    now = reading.ts
    tag = f"Batch {batch.code}"
    # Lid problems belong to the whole box, not one batch, so they are raised once per box.
    box = f"{reading.device}" if reading.device_id else "Storage box"
    _lid_alert(reading, box)
    if reading.door_class == "Opened often":
        _raise_alert(None, f"opened_often:{reading.device_id}", Alert.Level.INFO, "Opened often",
                     f"{box}: more than {OPENINGS_PER_HOUR} openings in the last hour. Keep the lid closed.", now)
    if result and result["state"] == "spoiling":
        _raise_alert(batch, "spoiling", Alert.Level.CRITICAL, "Spoilage confirmed",
                     f"{tag}: gas and weight loss confirm spoilage. Sell today or separate it.", now)
    elif result and result["days_left"] <= 1:
        _raise_alert(batch, "one_day", Alert.Level.WARNING, "About 1 day left",
                     f"{tag}: sell at a discount today or process it (e.g. into sauce).", now)


def _parse_ts(value):
    if value in (None, ""):
        return timezone.now()
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=dt_timezone.utc)
    parsed = datetime.fromisoformat(str(value))
    return parsed if timezone.is_aware(parsed) else timezone.make_aware(parsed)


REQUIRED = ("batch_id", "temp_c", "humidity", "gas_index")


def ingest_reading(payload, ip=None):
    if isinstance(payload.get("sensors"), dict):   # a raw frame with one id per sensor
        from .sensors import ingest_frame
        return ingest_frame(payload, ip)
    missing = [k for k in REQUIRED if payload.get(k) in (None, "")]
    if missing:
        raise ValueError(f"Missing fields: {', '.join(missing)}")

    now = timezone.now()
    device, _ = Device.objects.get_or_create(device_id=str(payload.get("device_id") or "box-01"))
    device.last_seen, device.last_ip = now, ip
    device.records_received += 1
    device.save(update_fields=["last_seen", "last_ip", "records_received"])

    code = str(payload["batch_id"])
    batch = Batch.objects.filter(code=code, status=Batch.Status.ACTIVE).first()
    if batch is None:
        batch = Batch.objects.create(code=code, produce=payload.get("produce") or "other", device=device)

    weight = payload.get("weight_g")
    # The first weight becomes the starting weight (W0), unless the sender says W0 is set separately
    # (scale calibrated on the server: the first grams are usually the reference mass, not the produce).
    if weight is not None and float(weight) >= MIN_START_G and not batch.start_weight_g \
            and payload.get("auto_w0", True):
        batch.initial_weight_g = float(weight)
        batch.save(update_fields=["initial_weight_g"])
    loss = payload.get("weight_loss_pct")
    if loss is None and weight is not None and batch.start_weight_g:
        loss = (batch.start_weight_g - float(weight)) / batch.start_weight_g * 100
    if weight is not None and float(weight) < MIN_START_G:
        loss = None   # empty tray: the produce was taken off, that is not weight loss

    reading = Reading.objects.create(
        batch=batch,
        device=device,
        ts=_parse_ts(payload.get("ts")),
        temp_c=float(payload["temp_c"]),
        humidity=float(payload["humidity"]),
        gas_index=float(payload["gas_index"]),
        weight_g=float(weight) if weight is not None else None,
        weight_loss_pct=float(loss or 0),
        openings=int(payload.get("openings") or 0),
        open_seconds=int(payload.get("open_seconds") or 0),
        door_class=payload.get("door_class") or "Closed",
        door_open=payload.get("door_open"),
    )
    result = predict(batch, reading)
    evaluate_alerts(batch, reading, result)
    return reading, result
