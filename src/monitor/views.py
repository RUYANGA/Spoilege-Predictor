import json
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.db.models import Count, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.timesince import timesince
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from . import sensors as sensor_lib
from . import notifications, services
from .forms import BatchForm
from .models import MIN_START_G, Alert, Batch, Device, Reading


# ======================= helpers =======================
# A batch is "online" while its box keeps sending readings for it (the box sends every few seconds).
BATCH_ONLINE = timedelta(minutes=3)


def _when(ts):
    """22:17 for today, 19 Dec 22:17 for older readings."""
    local = timezone.localtime(ts)
    return local.strftime("%H:%M") if local.date() == timezone.localdate() else local.strftime("%d %b %H:%M")


def _lid_json(latest):
    lid = sensor_lib.lid_now(latest)
    return {"label": lid["label"], "tone": lid["tone"], "for": lid["for"]} if lid else None


def _batch_summary(batch):
    latest = batch.latest_reading()
    result = services.predict(batch, latest) if latest else None
    online = bool(latest and timezone.now() - latest.ts < BATCH_ONLINE)
    return {
        "id": batch.id,
        "code": batch.code,
        "produce": batch.get_produce_display(),
        "produce_key": batch.produce,
        "days_stored": round(batch.days_stored, 1),
        "shelf_life": batch.shelf_life_days,
        "last_seen": _when(latest.ts) if latest else None,
        "last_seen_ago": timesince(latest.ts).split(",")[0] if latest else None,
        "online": online,
        "lid": _lid_json(latest) if online else None,   # a stale lid state would mislead
        "temp_c": latest.temp_c if latest else None,
        "humidity": latest.humidity if latest else None,
        "gas_index": latest.gas_index if latest else None,
        "weight_g": latest.weight_g if latest else None,
        # without a calibrated weight there is no weight loss to show (the stored 0 is a placeholder)
        "weight_loss_pct": latest.weight_loss_pct if latest and latest.weight_g is not None and batch.start_weight_g else None,
        "weight_loss_g": latest.weight_loss_g if latest else None,
        "door_class": latest.door_class if latest else None,
        "days_left": result["days_left"] if result else None,
        "baseline": result["baseline"] if result else None,
        "state": result["state"] if result else "waiting",
        "state_label": result["state_label"] if result else "Waiting for data",
        "action": result["action"] if result else "—",
        "confidence": result["confidence"] if result else None,
        "method": result["method"] if result else None,
    }


def _alert_dict(a):
    return {
        "id": a.id,
        "title": a.title,
        "message": a.message,
        "level": a.level,
        "batch": a.batch.code if a.batch else None,
        "batch_id": a.batch_id,
        "when": timezone.localtime(a.created_at).strftime("%d %b, %H:%M"),
        "resolved": a.resolved,
    }


def _client_ip(request):
    fwd = request.META.get("HTTP_X_FORWARDED_FOR")
    return fwd.split(",")[0].strip() if fwd else request.META.get("REMOTE_ADDR")


# ======================= pages =======================
def dashboard(request):
    return render(request, "monitor/dashboard.html", {"page": "dashboard"})


def batch_list(request):
    if request.method == "POST":
        form = BatchForm(request.POST)
        if form.is_valid():
            batch = form.save()
            messages.success(request, f"Batch {batch.code} added. Set BATCH_ID = \"{batch.code}\" on the ESP32.")
            return redirect("monitor:batch_detail", pk=batch.pk)
    else:
        form = BatchForm()

    show = request.GET.get("show", "active")
    batches = Batch.objects.annotate(n_readings=Count("readings"))
    if show == "active":
        batches = batches.filter(status=Batch.Status.ACTIVE)
    elif show == "closed":
        batches = batches.exclude(status=Batch.Status.ACTIVE)
    rows = []
    for b in batches.select_related("device"):
        summary = _batch_summary(b) if b.is_active else None
        rows.append({"batch": b, "summary": summary})
    counts = {
        "active": Batch.objects.filter(status=Batch.Status.ACTIVE).count(),
        "closed": Batch.objects.exclude(status=Batch.Status.ACTIVE).count(),
        "all": Batch.objects.count(),
    }
    return render(request, "monitor/batches.html", {
        "page": "batches", "rows": rows, "form": form, "show": show, "counts": counts,
    })


def batch_detail(request, pk):
    batch = get_object_or_404(Batch.objects.select_related("device"), pk=pk)
    latest = batch.latest_reading()
    result = services.predict(batch, latest) if latest else None
    alerts = batch.alerts.all()[:8]
    weight_fault, needs_calibration = None, False
    if latest is not None and latest.weight_g is None:
        m = latest.measurements.filter(sensor__sensor_id__endswith="/hx711").only("raw", "detail").first()
        weight_fault = (m.detail or {}).get("fault") if m else None
        needs_calibration = bool(weight_fault) and sensor_lib.weight_fault(m.raw, None) is None
    return render(request, "monitor/batch_detail.html", {
        "page": "batches", "batch": batch, "latest": latest, "result": result, "alerts": alerts,
        "weight_fault": weight_fault, "needs_calibration": needs_calibration,
        "loss_rate_g": result["features"]["loss_rate"] / 100 * batch.start_weight_g
        if result and batch.start_weight_g else None,
        "online": bool(latest and timezone.now() - latest.ts < BATCH_ONLINE),
        "lid": sensor_lib.lid_now(latest),
        "last_seen": _when(latest.ts) if latest else None,
        "last_seen_ago": timesince(latest.ts).split(",")[0] if latest else None,
        "n_readings": batch.readings.count(),
    })


@require_POST
def batch_action(request, pk):
    batch = get_object_or_404(Batch, pk=pk)
    action = request.POST.get("action")
    now = timezone.now()
    if action == "sold":
        batch.status, batch.closed_at = Batch.Status.SOLD, now
        messages.success(request, f"Batch {batch.code} marked as sold.")
    elif action == "spoiled":
        batch.status, batch.closed_at, batch.spoiled_at = Batch.Status.SPOILED, now, now
        messages.success(request, f"Batch {batch.code} marked as spoiled. Its real spoil time is saved for training.")
    elif action == "reopen":
        batch.status, batch.closed_at, batch.spoiled_at = Batch.Status.ACTIVE, None, None
        messages.info(request, f"Batch {batch.code} is back in storage.")
    batch.save()
    if action in ("sold", "spoiled"):
        batch.alerts.filter(resolved=False).update(resolved=True, resolved_at=now)
    return redirect("monitor:batch_detail", pk=pk)


def alert_list(request):
    show = request.GET.get("show", "open")
    alerts = Alert.objects.select_related("batch")
    if show == "open":
        alerts = alerts.filter(resolved=False)
    counts = {
        "open": Alert.objects.filter(resolved=False).count(),
        "all": Alert.objects.count(),
        "critical": Alert.objects.filter(resolved=False, level=Alert.Level.CRITICAL).count(),
    }
    return render(request, "monitor/alerts.html", {
        "page": "alerts", "alerts": alerts[:200], "show": show, "counts": counts,
    })


@require_POST
def alert_resolve(request, pk):
    if pk == 0:
        Alert.objects.filter(resolved=False).update(resolved=True, resolved_at=timezone.now())
        messages.success(request, "All alerts resolved.")
    else:
        Alert.objects.filter(pk=pk).update(resolved=True, resolved_at=timezone.now())
    return redirect(request.POST.get("next") or "monitor:alerts")


def device_page(request):
    devices = Device.objects.all()
    host = request.get_host()
    sample = {
        "device_id": "box-01", "batch_id": "B", "produce": "tomato",
        "temp_c": 27.0, "humidity": 82.0, "gas_index": 1.25, "weight_g": 1962,
        "weight_loss_pct": 1.9, "openings": 1, "open_seconds": 40,
        "door_class": "Closed",
    }
    return render(request, "monitor/device.html", {
        "page": "device", "devices": devices, "host": host,
        "api_key": settings.DEVICE_API_KEY, "sample_json": json.dumps(sample, indent=2),
        "total_readings": Reading.objects.count(),
        "email": {
            "smtp": bool(settings.EMAIL_HOST), "host": settings.EMAIL_HOST, "sender": settings.DEFAULT_FROM_EMAIL,
            "enabled": settings.ALERT_EMAILS_ENABLED, "min_level": settings.ALERT_EMAIL_MIN_LEVEL,
            "recipients": notifications.admin_recipients(),
        },
    })


@require_POST
def alert_email_test(request):
    """Admins: send a sample alert email to themselves to check the email settings."""
    if not request.user.is_staff:
        return redirect("monitor:device")
    if not request.user.email:
        messages.error(request, "Add an email address under My profile first.")
        return redirect("monitor:device")
    try:
        notifications.send_test_email(request.user)
    except Exception as exc:  # show SMTP problems instead of crashing
        messages.error(request, f"Could not send the test email: {exc}")
    else:
        where = "your inbox" if settings.EMAIL_HOST else "the server terminal (no EMAIL_HOST set)"
        messages.success(request, f"Test email sent to {request.user.email}. Check {where}.")
    return redirect("monitor:device")


# ======================= JSON API =======================
@csrf_exempt
@require_POST
def api_readings(request):
    """The ESP32 posts one JSON record per minute here."""
    if request.headers.get("X-API-KEY") != settings.DEVICE_API_KEY:
        return JsonResponse({"ok": False, "error": "Invalid or missing X-API-KEY"}, status=401)
    try:
        payload = json.loads(request.body or b"{}")
        records = payload if isinstance(payload, list) else [payload]   # a list = buffered records
        out = []
        for rec in records:
            reading, result = services.ingest_reading(rec, _client_ip(request))
            out.append({
                "reading_id": reading.id, "batch": reading.batch.code,
                "days_left": result["days_left"] if result else None,
                "state": result["state"] if result else None,
            })
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
    return JsonResponse({"ok": True, "saved": len(out), "results": out}, status=201)


@require_GET
def api_status(request):
    batches = [_batch_summary(b) for b in Batch.objects.filter(status=Batch.Status.ACTIVE)]
    batches.sort(key=lambda b: (b["days_left"] is None, b["days_left"] if b["days_left"] is not None else 0))
    with_data = [b for b in batches if b["temp_c"] is not None]
    devices = list(Device.objects.all())
    kpis = {
        "active": len(batches),
        "sell_today": sum(1 for b in with_data if b["days_left"] is not None and b["days_left"] <= 1),
        "sell_first": sum(1 for b in with_data if b["state"] == "ripe"),
        "avg_temp": round(sum(b["temp_c"] for b in with_data) / len(with_data), 1) if with_data else None,
        "avg_humidity": round(sum(b["humidity"] for b in with_data) / len(with_data)) if with_data else None,
        "warm_batches": sum(1 for b in with_data if b["temp_c"] > services.TEMP_WARM),
        "open_alerts": Alert.objects.filter(resolved=False).count(),
        "critical_alerts": Alert.objects.filter(resolved=False, level=Alert.Level.CRITICAL).count(),
        "devices_online": sum(1 for d in devices if d.is_online),
        "batches_online": sum(1 for b in batches if b["online"]),
        "devices_total": len(devices),
        "readings_today": Reading.objects.filter(ts__gte=timezone.now() - timedelta(hours=24)).count(),
    }
    alerts = [_alert_dict(a) for a in Alert.objects.filter(resolved=False).select_related("batch")[:5]]
    return JsonResponse({
        "server_time": timezone.localtime().strftime("%H:%M:%S"),
        "kpis": kpis, "batches": batches, "alerts": alerts,
        "system": _system_status(batches, kpis),
    })


@require_GET
def api_alerts_live(request):
    """Asked every second by every open page: alerts newer than ?after=<id>, and every lid that is open now."""
    newest = Alert.objects.order_by("-id").values_list("id", flat=True).first() or 0
    try:
        after = int(request.GET.get("after", newest))
    except ValueError:
        after = newest
    unresolved = Alert.objects.filter(resolved=False).select_related("batch")
    lids = []
    for device in Device.objects.all():
        latest = Reading.objects.filter(device=device).order_by("-ts").first()
        if not (latest and latest.door_open and timezone.now() - latest.ts < BATCH_ONLINE):
            continue
        alert = unresolved.filter(kind=f"lid_open:{device.pk}").first() if latest.door_class == "Left open" else None
        lid = _alert_dict(alert) if alert else {   # just opened: shown at once, without sound
            "id": f"open-{device.pk}", "level": "info", "title": "Lid is open", "quiet": True,
            "message": f"{device}: close it within {sensor_lib.LEFT_OPEN_S} seconds."}
        lids.append({**lid, "seconds": latest.open_seconds})
    new = unresolved.filter(id__gt=after).exclude(kind__startswith="lid_open:").order_by("id")[:5]
    return JsonResponse({"latest": newest, "new": [_alert_dict(a) for a in new], "lids": lids})


# ---------------- live system check (dashboard "System status") ----------------
LIVE_S, DELAYED_S = 10, 180          # newer than 10 s = live, up to 3 min = delayed, older = offline
SENSOR_ORDER = ["dht22-t", "dht22-h", "mq135", "hx711", "mc38"]
SENSOR_LABEL = {"dht22-t": "Temperature", "dht22-h": "Humidity", "mq135": "Gas", "hx711": "Weight", "mc38": "Lid"}


def _age_state(age):
    if age is None:
        return "off"
    return "ok" if age <= LIVE_S else "warn" if age <= DELAYED_S else "off"


def _ago(age):
    if age is None:
        return "never"
    if age < 60:
        return f"{age:.0f} s ago"
    if age < 3600:
        return f"{age // 60:.0f} min ago"
    return f"{age // 3600:.0f} h ago"


def _sensor_rows(now):
    from .models import Sensor
    rows = []
    for sensor in Sensor.objects.select_related("device"):
        ch = sensor_lib.channel_of(sensor.sensor_id)
        m = sensor.measurements.select_related("reading").order_by("-id").first()
        age = (now - m.reading.ts).total_seconds() if m else None
        state, value = _age_state(age), "—"
        detail = (m.detail or {}) if m else {}
        if m:
            if ch == "hx711" and detail.get("fault") and sensor_lib.weight_fault(m.raw, None) is None:
                state, value = ("warn" if state != "off" else "off"), "Calibrate again"   # signal fine, grams impossible
            elif detail.get("fault"):
                state, value = ("bad" if state != "off" else "off"), "Sensor fault"
            elif ch == "mc38":
                value = "Open" if m.raw else "Closed"
            elif m.calibrated is None:
                state = "warn" if state != "off" else "off"
                value = "Not calibrated" if ch == "hx711" else "No value"
            elif ch == "dht22-t":
                value = f"{m.calibrated:.1f} °C"
            elif ch == "dht22-h":
                value = f"{m.calibrated:.1f} %"
            elif ch == "mq135":
                value = f"index {m.calibrated:.2f}"
            elif ch == "hx711":
                value = f"{m.calibrated:,.0f} g"
        rows.append({"id": sensor.sensor_id, "label": SENSOR_LABEL.get(ch, ch), "model": sensor.model,
                     "state": state, "value": value, "ago": _ago(age),
                     "order": SENSOR_ORDER.index(ch) if ch in SENSOR_ORDER else 99})
    rows.sort(key=lambda r: r["order"])
    return rows


def _system_status(batches, kpis):
    now = timezone.now()
    last = Reading.objects.select_related("device").order_by("-ts").first()
    age = (now - last.ts).total_seconds() if last else None
    box_state = _age_state(age)
    per_min = Reading.objects.filter(ts__gte=now - timedelta(seconds=60)).count()
    total = Reading.objects.count()
    sensors = _sensor_rows(now)
    live_sensors = sum(1 for r in sensors if r["state"] == "ok")
    predicted = [b for b in batches if b["online"] and b["days_left"] is not None]
    soonest = min(predicted, key=lambda b: b["days_left"]) if predicted else None
    crit = kpis["critical_alerts"]
    steps = [
        {"key": "sense", "title": "Sense",
         "state": "ok" if sensors and live_sensors == len(sensors) else "off" if not live_sensors else "warn",
         "headline": f"{live_sensors} of {len(sensors)} sensors live" if sensors else "No sensors yet",
         "text": "Each sensor id, its latest value and how old it is."},
        {"key": "box", "title": "Box (ESP32)", "state": box_state,
         "headline": {"ok": "Online", "warn": "Delayed", "off": "Offline"}[box_state],
         "text": (f"{last.device.device_id} · last frame {_ago(age)}" if last else "No frame received yet.")},
        {"key": "send", "title": "Send (USB)", "state": "ok" if per_min and box_state == "ok" else box_state,
         "headline": f"{per_min} records / min",
         "text": f"{total:,} saved · {min(total, 10000) / 100:.0f} % of the 10,000 target"},
        {"key": "predict", "title": "Predict",
         "state": "ok" if predicted else ("warn" if batches else "off"),
         "headline": (f"{len(predicted)} batch{'es' if len(predicted) != 1 else ''} forecast" if predicted
                      else "Waiting for live data"),
         "text": (f"Batch {soonest['code']}: {soonest['days_left']} days left · {soonest['state_label']}" if soonest
                  else "Forecasts need a batch that is receiving readings.")},
        {"key": "act", "title": "Act",
         "state": "bad" if crit else "warn" if kpis["open_alerts"] else "ok",
         "headline": (f"{kpis['open_alerts']} open alert{'s' if kpis['open_alerts'] != 1 else ''}"
                      if kpis["open_alerts"] else "No open alerts"),
         "text": (f"{crit} critical · " if crit else "") + "sell-first list ranked live"},
    ]
    return {"steps": steps, "sensors": sensors, "checked": timezone.localtime(now).strftime("%H:%M:%S")}


def _downsample(qs, max_points=360):
    n = qs.count()
    step = max(n // max_points, 1)
    rows = list(qs.values("ts", "temp_c", "humidity", "gas_index", "weight_g", "weight_loss_pct", "openings"))
    return rows[::step] + ([rows[-1]] if rows and (n - 1) % step else [])


@require_GET
def api_batch_series(request, pk):
    batch = get_object_or_404(Batch, pk=pk)
    hours = request.GET.get("hours", "72")
    qs = batch.readings.order_by("ts")
    if hours != "all":
        last = qs.last()
        if last:
            qs = qs.filter(ts__gte=last.ts - timedelta(hours=int(hours)))
    rows = _downsample(qs)
    w0 = batch.start_weight_g
    return JsonResponse({
        "batch": batch.code,
        "labels": [timezone.localtime(r["ts"]).strftime("%d %b %H:%M") for r in rows],
        "temp_c": [round(r["temp_c"], 1) for r in rows],
        "humidity": [round(r["humidity"], 1) for r in rows],
        "gas_index": [round(r["gas_index"], 2) for r in rows],
        "weight_loss_g": [round(w0 - r["weight_g"], 1) if w0 and (r["weight_g"] or 0) >= MIN_START_G else None for r in rows],
        # the 2 % and 5 % limits, in grams for this batch
        "loss_limits_g": [round(w0 * p / 100, 1) for p in (services.LOSS_MEDIUM, services.LOSS_HIGH)] if w0 else [None, None],
        "weight_loss_pct": [round(r["weight_loss_pct"], 2) if r["weight_g"] is not None and batch.start_weight_g else None
                            for r in rows],
        "weight_g": [round(r["weight_g"], 1) if r["weight_g"] is not None else None for r in rows],
    })


@require_GET
def api_overview_series(request):
    """Gas index trend for every active batch over the last 72 h (dashboard chart)."""
    since = timezone.now() - timedelta(hours=72)
    out = []
    for b in Batch.objects.filter(status=Batch.Status.ACTIVE):
        rows = _downsample(b.readings.filter(ts__gte=since).order_by("ts"), 120)
        out.append({
            "code": b.code, "produce": b.get_produce_display(),
            "points": [{"x": timezone.localtime(r["ts"]).isoformat(), "y": round(r["gas_index"], 2)} for r in rows],
        })
    return JsonResponse({"series": out})
