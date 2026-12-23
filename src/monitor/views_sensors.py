"""Sensors & calibration page, the all-sensor graph, its data API and the CSV export."""
import csv
import math
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.contrib import messages
from django.db.models import Count, Max, Min
from django.http import JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET

from . import sensors as sensor_lib
from .forms import CalibrationForm
from .models import MIN_START_G, Batch, Calibration, Measurement, Reading, Sensor

TARGET_RECORDS = 10_000
MAX_POINTS = 1500   # points per series sent to the graph; longer ranges are averaged into buckets


def _collection_stats():
    agg = Reading.objects.aggregate(n=Count("id"), first=Min("ts"), last=Max("ts"))
    frames = Reading.objects.filter(measurements__isnull=False).distinct().count()
    recent = Reading.objects.filter(ts__gte=timezone.now() - timedelta(minutes=10)).count()
    per_min = recent / 10
    left = max(TARGET_RECORDS - agg["n"], 0)
    return {
        "records": agg["n"], "frames": frames, "measurements": Measurement.objects.count(),
        "first": agg["first"], "last": agg["last"], "target": TARGET_RECORDS,
        "pct": min(round(agg["n"] / TARGET_RECORDS * 100, 1), 100),
        "per_min": round(per_min, 1), "left": left,
        "eta_h": round(left / per_min / 60, 1) if per_min and left else None,
    }


def sensors_page(request):
    form = CalibrationForm(request.POST or None)
    if request.method == "POST":
        if not request.user.is_staff:
            messages.error(request, "Only admins can calibrate sensors.")
            return redirect("monitor:sensors")
        action = request.POST.get("action", "")
        if action.startswith("scale_"):
            return _scale_action(request, action)
        if request.POST.get("action") == "reset":
            sensor = get_object_or_404(Sensor, pk=request.POST.get("sensor_pk"))
            sensor_lib.reset_calibration(sensor, request.user.username)
            messages.info(request, f"{sensor.sensor_id}: correction removed (gain 1, offset 0).")
            return redirect("monitor:sensors")
        if form.is_valid():
            d = form.cleaned_data
            sensor = d["sensor"]
            read1 = d["reading_1"]
            if read1 is None:
                read1, n = sensor_lib.recent_value(sensor)
                if read1 is None:
                    messages.error(request, f"{sensor.sensor_id} sent no values in the last 60 s. Type the sensor reading.")
                    return render(request, "monitor/sensors.html", _sensors_context(form))
            try:
                entry = sensor_lib.calibrate(sensor, d["reference_name"], d["reference_1"], read1,
                                             d["reference_2"], d["reading_2"], request.user.username, d["note"])
            except ValueError as exc:
                form.add_error(None, str(exc))
            else:
                messages.success(request, f"{sensor.sensor_id} calibrated: corrected = {entry.gain:.4f} × value "
                                          f"{'+' if entry.offset >= 0 else '−'} {abs(entry.offset):.3f} {sensor.unit}. "
                                          "New records use it from now on.")
                return redirect("monitor:sensors")
    return render(request, "monitor/sensors.html", _sensors_context(form))


def _scale_sensor():
    return Sensor.objects.filter(sensor_id__endswith="/hx711").order_by("-id").first()


def _scale_action(request, action):
    sensor = _scale_sensor()
    if sensor is None:
        messages.error(request, "No weight sensor has reported yet. Start the USB reader first.")
        return redirect(f"{request.path}#scale")
    user = request.user.username
    try:
        fault = _signal_fault(sensor)
        if fault:
            raise ValueError(f"The weight sensor is not giving a real signal ({fault}). "
                             "Fix the wiring first, wait for a few steady readings, then try again.")
        if action == "scale_zero":
            raw, spread, n = sensor_lib.scale_zero(sensor, user)
            messages.success(request, f"Zero saved: empty tray = {raw:,.0f} counts (from {n} readings). "
                                      "Now put a known weight on the tray and enter its mass.")
        elif action == "scale_span":
            try:
                mass = float(request.POST.get("mass", ""))
            except ValueError:
                mass = 0
            if mass <= 0:
                raise ValueError("Enter the known mass in grams, e.g. 500.")
            scale = sensor_lib.scale_span(sensor, mass, user)
            messages.success(request, f"Scale saved: {scale:,.2f} counts per gram. Weight now shows in grams.")
        elif action == "scale_start":
            grams = _current_grams(sensor)
            reading = Reading.objects.filter(device=sensor.device).select_related("batch").order_by("-ts").first()
            if grams is None or reading is None:
                raise ValueError("No weight in grams yet. Calibrate zero and span first.")
            if _span_missing(sensor):
                raise ValueError("Step 2 is missing: put the known weight on the empty tray, wait 20 s and press "
                                 "Set span. Then put the produce on and press Set starting weight.")
            if sensor_lib.weight_fault(1, grams):
                raise ValueError(f"{grams:,.0f} g cannot be right for this scale. Re-do Set zero and Set span first.")
            if grams < MIN_START_G:
                raise ValueError(f"The scale shows {grams:,.0f} g, so there is no produce on it. Put the produce on "
                                 "the tray and wait 20 s. If it is already on, do Set zero and Set span again.")
            batch = reading.batch
            batch.initial_weight_g = round(grams, 1)
            batch.save(update_fields=["initial_weight_g"])
            messages.success(request, f"Batch {batch.code}: starting weight set to {grams:,.1f} g. "
                                      "Weight loss is measured from this value.")
    except ValueError as exc:
        messages.error(request, str(exc))
    return redirect(f"{request.path}#scale")


def _current_grams(sensor):
    raw, _, _ = sensor_lib.raw_window(sensor)
    if raw is None or not sensor.raw_scale:
        return None
    return sensor.correct(sensor_lib.scale_grams(raw, sensor.raw_tare, sensor.raw_scale))


def _latest_fault(sensor):
    """The fault reason on the weight sensor's newest measurement, if it was rejected."""
    m = sensor.measurements.order_by("-id").only("detail").first()
    return (m.detail or {}).get("fault") if m else None


def _signal_fault(sensor):
    """A broken signal only (nothing connected, full scale). Grams outside the scale's range are not
    counted: that is what an outdated calibration looks like, and calibrating again is the cure."""
    m = sensor.measurements.order_by("-id").only("raw").first()
    return sensor_lib.weight_fault(m.raw, None) if m else None


def _span_missing(sensor):
    """No known weight has been measured since the last Set zero, so grams still use an older span."""
    if not sensor.raw_scale:
        return True
    zero = sensor.calibrations.filter(note__startswith="scale zero").first()   # newest first
    return bool(zero and (sensor.calibrated_at is None or sensor.calibrated_at < zero.created_at))


def _scale_context():
    sensor = _scale_sensor()
    if sensor is None:
        return None
    raw, spread, n = sensor_lib.raw_window(sensor)
    latest = Reading.objects.filter(device=sensor.device).select_related("batch").order_by("-ts").first()
    noisy = spread is not None and spread > 300
    return {
        "sensor": sensor, "raw": raw, "spread": spread, "n": n, "noisy": noisy,
        "fault": _latest_fault(sensor), "signal_fault": _signal_fault(sensor),
        "grams": _current_grams(sensor), "tare": sensor.raw_tare, "scale": sensor.raw_scale,
        "batch": latest.batch if latest else None,
        "step": 1 if sensor.raw_tare is None else 2 if _span_missing(sensor) else 3,
    }


def _sensors_context(form):
    rows = []
    for s in Sensor.objects.select_related("device"):
        latest = s.measurements.select_related("reading").order_by("-id").first()
        avg, n = sensor_lib.recent_value(s)
        info = sensor_lib.CHANNELS.get(sensor_lib.channel_of(s.sensor_id), {})
        rows.append({"sensor": s, "latest": latest, "avg60": avg, "n60": n, "formula": info.get("formula", "")})
    return {
        "page": "sensors", "rows": rows, "form": form, "stats": _collection_stats(), "scale": _scale_context(),
        "calibrations": Calibration.objects.select_related("sensor")[:25],
        "channels": sensor_lib.CHANNELS,
        "consts": {"adc_max": sensor_lib.ADC_MAX, "vref": sensor_lib.ADC_VREF, "vcc": sensor_lib.GAS_VCC,
                   "rl": sensor_lib.GAS_RL_KOHM},
    }


def sensor_graph(request):
    return render(request, "monitor/sensor_graph.html", {"page": "graph", "stats": _collection_stats()})


def _ms(value, default):
    """Epoch milliseconds from the query string -> aware datetime."""
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=dt_timezone.utc)
    except (TypeError, ValueError):
        return default


def _range(request):
    now = timezone.now()
    end = _ms(request.GET.get("to"), now)
    start = _ms(request.GET.get("from"), end - timedelta(hours=1))
    qs = Reading.objects.filter(ts__gte=start, ts__lte=end).order_by("ts")
    if request.GET.get("device"):
        qs = qs.filter(device__device_id=request.GET["device"])
    if request.GET.get("batch"):
        qs = qs.filter(batch_id=request.GET["batch"])
    return start, end, qs


def _mean(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


@require_GET
def api_sensor_series(request):
    """All sensors on one shared time axis: each point is one record (or the mean of a bucket)."""
    start, end, qs = _range(request)
    fields = ("ts", "temp_c", "humidity", "gas_index", "weight_g", "weight_loss_pct", "door_open", "batch_id")
    rows = list(qs.values_list(*fields))
    n = len(rows)
    size = max(math.ceil(n / MAX_POINTS), 1)
    out = {k: [] for k in ("t", "temp_c", "humidity", "gas_index", "weight_g", "weight_loss_pct", "door_open", "batch")}
    for i in range(0, n, size):
        chunk = rows[i:i + size]
        mid = chunk[len(chunk) // 2]
        out["t"].append(int(mid[0].timestamp() * 1000))
        out["batch"].append(mid[-1])
        for j, key in enumerate(fields[1:-1], start=1):
            col = [r[j] for r in chunk]
            if key == "door_open":
                vals = [v for v in col if v is not None]
                out[key].append(int(any(vals)) if vals else None)
            else:
                v = _mean(col)
                out[key].append(round(v, 3) if v is not None else None)
    first_last = qs.aggregate(first=Min("ts"), last=Max("ts"))
    in_view = set(out["batch"])
    batches = [
        {"id": b.pk, "code": b.code, "produce": b.get_produce_display(), "status": b.get_status_display(),
         "stored": timezone.localtime(b.stored_at).strftime("%d %b %H:%M"), "in_view": b.pk in in_view}
        for b in Batch.objects.filter(readings__isnull=False).distinct().order_by("-stored_at")
    ]
    return JsonResponse({
        "batches": batches,
        "from": int(start.timestamp() * 1000), "to": int(end.timestamp() * 1000),
        "records": n, "bucket": size, **out,
        "first": int(first_last["first"].timestamp() * 1000) if first_last["first"] else None,
        "server_time": timezone.localtime().strftime("%H:%M:%S"),
    })


def _r(v):
    return "" if v is None else round(v, 4)


class _Echo:
    def write(self, value):
        return value


def export_csv(request):
    """Every record with one column group per sensor id: raw, converted, calibrated. Same timestamp per row."""
    qs = Reading.objects.select_related("device", "batch").order_by("ts")
    if request.GET.get("from") or request.GET.get("to"):
        _, _, qs = _range(request)
        qs = qs.select_related("device", "batch")
    sensors = list(Sensor.objects.order_by("sensor_id"))
    header = ["timestamp", "device_id", "batch", "temp_c", "humidity_pct", "gas_index", "weight_g",
              "weight_loss_g", "weight_loss_pct", "door_open", "door_class"]
    for s in sensors:
        header += [f"{s.sensor_id} raw ({s.raw_unit})", f"{s.sensor_id} value ({s.unit})",
                   f"{s.sensor_id} calibrated ({s.unit})"]

    def rows():
        writer = csv.writer(_Echo())
        yield writer.writerow(header)
        for r in qs.prefetch_related("measurements").iterator(chunk_size=2000):
            ms = {m.sensor_id: m for m in r.measurements.all()}
            row = [timezone.localtime(r.ts).isoformat(timespec="milliseconds"),
                   r.device.device_id if r.device else "", r.batch.code, r.temp_c, r.humidity, r.gas_index,
                   r.weight_g, _r(r.weight_loss_g), r.weight_loss_pct, "" if r.door_open is None else int(r.door_open), r.door_class]
            for s in sensors:
                m = ms.get(s.pk)
                row += [m.raw, _r(m.value), _r(m.calibrated)] if m else ["", "", ""]
            yield writer.writerow(row)

    name = f"sensor-data-{timezone.localtime():%Y%m%d-%H%M}.csv"
    resp = StreamingHttpResponse(rows(), content_type="text/csv")
    resp["Content-Disposition"] = f'attachment; filename="{name}"'
    return resp
