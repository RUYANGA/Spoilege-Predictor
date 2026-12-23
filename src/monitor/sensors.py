"""
Sensor registry, raw -> unit conversion and reference calibration.

The box sends one *frame* every 2 s. A frame names every sensor channel by a unique id
("<device>/<channel>") and carries its RAW value, plus the board's own calibration
constants (tare, scale factor, R0, W0):

    {"device_id": "box-01", "seq": 812, "batch_id": "C", "produce": "tomato",
     "sensors": {"box-01/dht22-t": 245, "box-01/dht22-h": 705, "box-01/mq135": 1302.4,
                 "box-01/hx711": 85620.5, "box-01/mc38": 0},
     "cal": {"tare": 1406.0, "scale": 167.2, "r0": 61.8, "w0": 1508.0},
     "openings": 0, "open_s": 0}

Every channel is converted with the formulas below (the same ones the firmware uses for
its LCD), then corrected with the channel's reference calibration:
    calibrated = gain x converted + offset
All channels of a frame are stored with ONE shared timestamp (one Reading, one
Measurement per channel).
"""
import re
import statistics
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import Batch, Calibration, Device, Measurement, Reading, Sensor

# ---------------- hardware constants (must match the firmware) ----------------
ADC_MAX = 4095          # ESP32 ADC, 12 bits
ADC_VREF = 3.3          # V at full scale (11 dB attenuation)
GAS_VCC = 3.3           # MQ-135 supplied from 3.3 V, no divider
GAS_RL_KOHM = 10.0      # MQ-135 load resistor (cancels out in R0 / Rs)
LEFT_OPEN_S = 5 * 60    # lid open this long = "Left open"
MAX_OPENINGS_PER_FRAME = 5   # more than this between two frames is electrical noise, not a person
OPENINGS_PER_HOUR = 5   # more than this in an hour = "Opened often"
R0_NOTE = "gas_r0_kohm="
LEGACY_V_NOTE = "usb_gas_baseline_v="   # baseline voltage saved by older versions of the USB reader

# channel -> description. The id a board sends is "<device_id>/<channel>".
CHANNELS = {
    "dht22-t": {
        "kind": Sensor.Kind.TEMPERATURE, "model": "DHT22", "quantity": "Temperature", "unit": "°C",
        "raw_unit": "DHT22 data word (0.1 °C steps)",
        "formula": "T [°C] = raw / 10",
    },
    "dht22-h": {
        "kind": Sensor.Kind.HUMIDITY, "model": "DHT22", "quantity": "Relative humidity", "unit": "% RH",
        "raw_unit": "DHT22 data word (0.1 % RH steps)",
        "formula": "RH [%] = raw / 10",
    },
    "mq135": {
        "kind": Sensor.Kind.GAS, "model": "MQ-135", "quantity": "Gas index (R0 / Rs)", "unit": "R0/Rs",
        "raw_unit": "ADC counts (0-4095)",
        "formula": "V = raw / 4095 x 3.3 ;  Rs = RL x (3.3 - V) / V ;  index = R0 / Rs",
    },
    "hx711": {
        "kind": Sensor.Kind.WEIGHT, "model": "HX711 + 5 kg load cell", "quantity": "Weight", "unit": "g",
        "raw_unit": "HX711 counts (24-bit)",
        "formula": "W [g] = (raw - tare) / scale ;  loss [%] = (W0 - W) / W0 x 100",
    },
    "mc38": {
        "kind": Sensor.Kind.DOOR, "model": "MC-38 reed switch", "quantity": "Lid state", "unit": "0 closed / 1 open",
        "raw_unit": "GPIO level (pull-up)",
        "formula": "open = raw (1 = magnet away = lid open)",
    },
}


def channel_of(sensor_id):
    return sensor_id.rsplit("/", 1)[-1].lower()


def get_sensor(device, sensor_id):
    info = CHANNELS.get(channel_of(sensor_id))
    defaults = {
        "device": device,
        "kind": info["kind"] if info else Sensor.Kind.OTHER,
        "model": info["model"] if info else "Unknown",
        "quantity": info["quantity"] if info else sensor_id,
        "unit": info["unit"] if info else "",
        "raw_unit": info["raw_unit"] if info else "raw",
    }
    sensor, _ = Sensor.objects.get_or_create(sensor_id=sensor_id, defaults=defaults)
    return sensor


# ---------------- conversion formulas ----------------
def gas_volts(adc):
    return adc / ADC_MAX * ADC_VREF


def gas_rs_kohm(volts):
    """MQ-135 sensing resistance from the voltage over the load resistor."""
    if volts is None or volts <= 0.02 or volts >= GAS_VCC - 0.05:
        return None   # no signal, or the sensor is saturated
    return GAS_RL_KOHM * (GAS_VCC - volts) / volts


def batch_r0(batch, rs_now):
    """R0 for a batch when the board has none yet: the first clean reading of the batch."""
    m = re.search(re.escape(R0_NOTE) + r"([\d.]+)", batch.notes or "")
    if m:
        return float(m.group(1))
    legacy = re.search(re.escape(LEGACY_V_NOTE) + r"([\d.]+)", batch.notes or "")
    if legacy:   # keep the batch's existing baseline, so its gas index does not jump
        rs_legacy = gas_rs_kohm(float(legacy.group(1)))
        if rs_legacy:
            rs_now = rs_legacy
    batch.notes = (batch.notes + "\n" if batch.notes else "") + f"{R0_NOTE}{rs_now:.3f}"
    batch.save(update_fields=["notes"])
    return rs_now


ZERO_BAND_G, ZERO_BAND_COUNTS = 5, 100   # this close to the saved zero is noise: show exactly 0 g


def scale_grams(raw, tare, scale):
    """Raw counts -> grams, with small noise around the empty tray shown as 0 (like a shop scale)."""
    counts = raw - (tare or 0)
    grams = counts / scale
    return 0.0 if abs(counts) <= ZERO_BAND_COUNTS or abs(grams) <= ZERO_BAND_G else grams


def convert(channel, raw, cal, batch, sensor=None, provided=None):
    """Raw value -> (converted value, intermediate steps).

    `provided` is a value the board already converted itself (e.g. grams printed by a calibrated
    board); when given it is used as the converted value."""
    if provided is not None:      # the board's own calibration wins; the raw value is still stored
        return provided, {"note": "converted on the board"}
    if raw is None:
        return None, {}
    if channel in ("dht22-t", "dht22-h"):
        return raw / 10.0, {}
    if channel == "mq135":
        v = gas_volts(raw)
        rs = gas_rs_kohm(v)
        detail = {"volts": round(v, 4), "rs_kohm": round(rs, 3) if rs else None}
        if rs is None:
            return None, detail
        r0 = cal.get("r0") or batch_r0(batch, rs)
        detail["r0_kohm"] = round(r0, 3)
        return r0 / rs, detail
    if channel == "hx711":
        scale, tare = cal.get("scale") or 0, cal.get("tare") or 0
        if scale:                                         # calibrated on the board (t, c)
            return (raw - tare) / scale, {"tare": tare, "scale": scale, "by": "board"}
        if sensor is not None and sensor.raw_scale:       # calibrated on the server (Sensors page)
            return scale_grams(raw, sensor.raw_tare, sensor.raw_scale), {
                "tare": sensor.raw_tare, "scale": sensor.raw_scale, "by": "server"}
        return None, {"note": "scale not calibrated"}
    if channel == "mc38":
        return float(raw >= 0.5), {}
    return raw, {}


# A 5 kg load cell plus the tray can never read outside this range. Anything else is a wiring
# fault (loose wire, HX711 not answering), not produce, so it is stored as raw only.
WEIGHT_MIN_G, WEIGHT_MAX_G = -100.0, 5500.0
HX711_LIMIT = 8_388_607   # 24-bit signed full scale


def weight_fault(raw, grams):
    """Why a weight reading cannot be real, or None when it is plausible."""
    if raw is None:
        return None
    if raw == 0:
        return "HX711 sent exactly 0 (not connected or not answering)"
    if abs(raw) >= HX711_LIMIT:
        return "HX711 at full scale (load-cell wire loose)"
    if grams is not None and not (WEIGHT_MIN_G <= grams <= WEIGHT_MAX_G):
        return f"{grams:,.0f} g is outside what a 5 kg load cell can read"
    return None


def _num(v):
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


# ---------------- ingest one frame ----------------
@transaction.atomic
def ingest_frame(frame, ip=None):
    from .services import ingest_reading   # here to avoid a circular import

    code = str(frame.get("batch_id") or "").strip()
    if not code:
        raise ValueError("Missing batch_id")
    device, _ = Device.objects.get_or_create(device_id=str(frame.get("device_id") or "box-01"))
    batch = Batch.objects.filter(code=code, status=Batch.Status.ACTIVE).first()
    if batch is None:
        batch = Batch.objects.create(code=code, produce=frame.get("produce") or "other", device=device)
    cal = {k: _num(v) for k, v in (frame.get("cal") or {}).items()}
    provided = {k: _num(v) for k, v in (frame.get("values") or {}).items()}

    rows, by_channel = [], {}
    for sensor_id, raw in (frame.get("sensors") or {}).items():
        sensor = get_sensor(device, sensor_id)
        raw = _num(raw)
        value, detail = convert(channel_of(sensor_id), raw, cal, batch, sensor, provided.get(sensor_id))
        calibrated = value if sensor.kind == Sensor.Kind.DOOR else sensor.correct(value)
        if channel_of(sensor_id) == "hx711":
            fault = weight_fault(raw, calibrated)
            if fault:   # keep the raw count for diagnosis, but never show it as grams
                detail = {**detail, "fault": fault, "rejected_g": None if calibrated is None else round(calibrated, 1)}
                value = calibrated = None
        rows.append((sensor, raw, value, calibrated, detail))
        by_channel[channel_of(sensor_id)] = calibrated

    missing = [n for n, ch in (("temperature", "dht22-t"), ("humidity", "dht22-h"), ("gas", "mq135"))
               if by_channel.get(ch) is None]
    if missing:
        raise ValueError(f"No {', '.join(missing)} value in this frame (check the sensor wiring)")

    weight = by_channel.get("hx711")
    w0 = cal.get("w0") or 0
    hx = next((r for r in rows if channel_of(r[0].sensor_id) == "hx711"), None)
    loss = (w0 - hx[2]) / w0 * 100 if (w0 > 0 and hx and hx[2] is not None) else _num(frame.get("weight_loss_pct"))
    # otherwise ingest_reading works the loss out from the batch's starting weight

    door = by_channel.get("mc38")
    openings = int(_num(frame.get("openings")) or 0)
    if openings > MAX_OPENINGS_PER_FRAME:
        # nobody opens a lid this often between two frames: the switch wire is loose or touches
        # another signal. Keep the count as a diagnosis on the lid measurement, do not count it.
        for r in rows:
            if channel_of(r[0].sensor_id) == "mc38":
                r[4]["fault"] = f"lid signal noise: {openings} changes in one frame (loose wire?)"
        openings = 0
    payload = {
        "device_id": device.device_id, "batch_id": code, "produce": frame.get("produce"),
        "temp_c": round(by_channel["dht22-t"], 2),
        "humidity": round(by_channel["dht22-h"], 2),
        "gas_index": round(by_channel["mq135"], 3),
        "weight_g": round(weight, 1) if weight is not None else None,
        "weight_loss_pct": round(loss, 2) if loss is not None else None,
        "openings": openings,
        "open_seconds": int(_num(frame.get("open_s")) or 0),
        "door_class": door_class(device, door, _num(frame.get("open_s")) or 0, openings),
        "ts": frame.get("ts"),
        # W0 comes from the board (n) or from "Set starting weight" on the Sensors page
        "auto_w0": bool(hx and hx[4].get("by") == "board") or w0 > 0,
    }
    reading, result = ingest_reading(payload, ip)
    if door is not None:
        reading.door_open = bool(door)
        reading.save(update_fields=["door_open"])
    Measurement.objects.bulk_create([
        Measurement(reading=reading, sensor=s, raw=raw, value=value, calibrated=calibrated, detail=detail)
        for s, raw, value, calibrated, detail in rows
    ])
    return reading, result


def door_class(device, door, open_s, openings_now):
    if door is None:
        return "Closed"
    if door and open_s >= LEFT_OPEN_S:
        return "Left open"
    hour = Reading.objects.filter(device=device, ts__gte=timezone.now() - timedelta(hours=1))
    total = sum(hour.values_list("openings", flat=True)) + openings_now
    return "Opened often" if total > OPENINGS_PER_HOUR else "Closed"


def lid_now(latest):
    """The lid right now, from the newest reading: open/closed, since when, and a label.
    None when the box has no lid switch (MC-38) or has never reported it."""
    if latest is None or latest.door_open is None:
        return None
    is_open = bool(latest.door_open)
    same_box = Reading.objects.filter(device_id=latest.device_id, ts__lte=latest.ts)
    other = same_box.filter(door_open=not is_open).order_by("-ts").values_list("ts", flat=True).first()
    first = same_box.filter(door_open=is_open)
    if other is not None:
        first = first.filter(ts__gt=other)
    since = first.order_by("ts").values_list("ts", flat=True).first() or latest.ts
    seconds = max((timezone.now() - since).total_seconds(), 0)
    if not is_open:
        label, tone = "Closed", "fresh"
    elif seconds >= LEFT_OPEN_S:
        label, tone = "Left open", "spoiling"
    else:
        label, tone = "Open", "ripe"
    return {"open": is_open, "since": since, "seconds": int(seconds), "label": label, "tone": tone,
            "for": _duration(seconds)}


def _duration(seconds):
    s = int(seconds)
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min"
    if s < 86400:
        return f"{s // 3600} h {s % 3600 // 60} min"
    return f"{s // 86400} d {s % 86400 // 3600} h"


# ---------------- reference calibration ----------------
def recent_value(sensor, seconds=60):
    """Average converted (uncorrected) value of the last `seconds`, to compare with a reference."""
    since = timezone.now() - timedelta(seconds=seconds)
    values = list(sensor.measurements.filter(reading__ts__gte=since, value__isnull=False)
                  .values_list("value", flat=True))
    return (round(statistics.mean(values), 3), len(values)) if values else (None, 0)


def calibrate(sensor, reference_name, ref1, read1, ref2=None, read2=None, user="", note=""):
    """One point: offset only. Two points: gain and offset through both points."""
    if ref2 is not None and read2 is not None:
        if abs(read2 - read1) < 1e-9:
            raise ValueError("The two sensor readings must be different.")
        gain = (ref2 - ref1) / (read2 - read1)
        offset = ref1 - gain * read1
    else:
        ref2 = read2 = None
        gain, offset = 1.0, ref1 - read1
    entry = Calibration.objects.create(
        sensor=sensor, created_by=user, reference_name=reference_name, reference_1=ref1, reading_1=read1,
        reference_2=ref2, reading_2=read2, gain=gain, offset=offset, note=note,
    )
    sensor.gain, sensor.offset = gain, offset
    sensor.reference, sensor.calibrated_at = reference_name, entry.created_at
    sensor.save(update_fields=["gain", "offset", "reference", "calibrated_at"])
    return entry


def reset_calibration(sensor, user=""):
    Calibration.objects.create(sensor=sensor, created_by=user, reference_name="Reset to factory conversion",
                               reference_1=0, reading_1=0, gain=1.0, offset=0.0, note="reset")
    sensor.gain, sensor.offset, sensor.reference, sensor.calibrated_at = 1.0, 0.0, "", None
    sensor.save(update_fields=["gain", "offset", "reference", "calibrated_at"])


# ---------------- scale calibration on the server (from raw HX711 counts) ----------------
def raw_window(sensor, last=3, max_age=90):
    """Latest raw counts: (median of the last `last` readings, spread of the last 10, count).

    The reader already stores each raw weight as a median of 5 blocks (spikes removed), so the
    last 3 stored values reflect what is on the tray ~15 s after a change."""
    since = timezone.now() - timedelta(seconds=max_age)
    raws = list(sensor.measurements.filter(reading__ts__gte=since, raw__isnull=False)
                .order_by("-id").values_list("raw", flat=True)[:10])
    if not raws:
        return None, None, 0
    med = statistics.median(raws[:last])
    center = statistics.median(raws)
    spread = statistics.median([abs(r - center) for r in raws])   # robust spread (MAD)
    return med, spread, len(raws[:last])


ZERO_MAX_SPREAD = 300    # counts; a steady empty tray varies by about 30-110
SPAN_MIN_RATIO = 20      # the known weight must move the signal this many times more than its noise


def scale_zero(sensor, user=""):
    raw, spread, n = raw_window(sensor)
    if raw is None:
        raise ValueError("No raw weight received in the last 90 s. Is the USB reader running?")
    if spread > ZERO_MAX_SPREAD:
        raise ValueError(f"The signal is not steady yet (±{spread:,.0f} counts). Take everything off the tray, "
                         "do not touch the box for 20 s, then press Set zero again.")
    sensor.raw_tare = raw
    sensor.save(update_fields=["raw_tare"])
    Calibration.objects.create(sensor=sensor, created_by=user, reference_name="Empty tray (0 g)",
                               reference_1=0, reading_1=raw, gain=sensor.gain, offset=sensor.offset,
                               note=f"scale zero · {n} samples · spread ±{spread:.0f} counts")
    return raw, spread, n


def scale_span(sensor, mass_g, user=""):
    if sensor.raw_tare is None:
        raise ValueError("Set the zero first, with the tray empty.")
    raw, spread, n = raw_window(sensor)
    if raw is None:
        raise ValueError("No raw weight received in the last 90 s. Is the USB reader running?")
    counts = raw - sensor.raw_tare
    if abs(counts) < 50:
        raise ValueError(f"The raw value hardly changed ({counts:+.0f} counts). Is the weight on the tray, "
                         "and is the load cell mounted so it can bend?")
    if abs(counts) < SPAN_MIN_RATIO * spread:
        raise ValueError(f"The signal is not clear enough (changed {counts:+,.0f} counts, moving by ±{spread:,.0f}). "
                         "Leave the weight on without touching it for 20 s, then press Set span again. If it still "
                         "fails, take everything off and redo Set zero: the tray must be empty for that step.")
    sensor.raw_scale = counts / mass_g
    sensor.reference = f"Known mass {mass_g:g} g"
    sensor.calibrated_at = timezone.now()
    sensor.save(update_fields=["raw_scale", "reference", "calibrated_at"])
    Calibration.objects.create(sensor=sensor, created_by=user, reference_name=f"Known mass {mass_g:g} g",
                               reference_1=0, reading_1=sensor.raw_tare, reference_2=mass_g, reading_2=raw,
                               gain=1 / sensor.raw_scale, offset=-sensor.raw_tare / sensor.raw_scale,
                               note=f"scale span · {sensor.raw_scale:.2f} counts/g · {n} samples")
    return sensor.raw_scale
