"""Create, edit and delete pages for batches, storage boxes, readings and alerts.

Everyone who can log in may edit batches and reopen alerts. Deleting, and changing boxes or
readings, is for admins. Measured values are never editable: they are the evidence the
predictions and the training data are built on."""
from datetime import timedelta
from functools import wraps

from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Avg, Count, Max, Min, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from .forms import BatchEditForm, DeviceForm, ReadingFilterForm
from .models import Alert, Batch, Device, Reading

PAGE_SIZE = 50


def admin_only(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_staff:
            messages.error(request, "Only admins can do this.")
            return redirect("monitor:dashboard")
        return view(request, *args, **kwargs)
    return wrapper


def _back(request, fallback):
    nxt = request.POST.get("next", "")
    if url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(nxt)
    return redirect(fallback)


def _plural(n, word):
    return f"{n:,} {word}{'' if n == 1 else 's'}"


# ======================= batches =======================
def batch_edit(request, pk):
    batch = get_object_or_404(Batch, pk=pk)
    form = BatchEditForm(request.POST or None, instance=batch)
    if request.method == "POST" and form.is_valid():
        batch = form.save()
        messages.success(request, f"Batch {batch.code} saved.")
        return redirect("monitor:batch_detail", pk=pk)
    saved = Batch.objects.get(pk=pk)   # a rejected form has already changed `batch` in memory
    return render(request, "monitor/batch_form.html", {
        "page": "batches", "form": form, "batch": saved, "receiving": saved.is_receiving,
        "n_readings": saved.readings.count(), "n_alerts": saved.alerts.count(),
    })


@admin_only
@require_POST
def batch_delete(request, pk):
    batch = get_object_or_404(Batch, pk=pk)
    if batch.is_receiving:
        messages.error(request, f"Batch {batch.code} is receiving data now. Stop the USB reader (or mark the batch "
                                "sold or spoiled), wait 3 minutes, then delete it.")
        return redirect("monitor:batch_edit", pk=pk)
    n = batch.readings.count()
    code = batch.code
    batch.delete()
    messages.success(request, f"Batch {code} and its {_plural(n, 'reading')} were deleted.")
    return redirect("monitor:batches")


# ======================= storage boxes =======================
@admin_only
def device_create(request):
    form = DeviceForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        device = form.save()
        messages.success(request, f"Box {device} added. Use DEVICE_ID \"{device.device_id}\" in its firmware.")
        return redirect("monitor:device")
    return render(request, "monitor/device_form.html", {"page": "device", "form": form})


@admin_only
def device_edit(request, pk):
    device = get_object_or_404(Device, pk=pk)
    form = DeviceForm(request.POST or None, instance=device)
    if request.method == "POST" and form.is_valid():
        device = form.save()
        messages.success(request, f"Box {device} saved.")
        return redirect("monitor:device")
    return render(request, "monitor/device_form.html", {
        "page": "device", "form": form, "device": Device.objects.get(pk=pk),
        "n_readings": device.readings.count(), "n_batches": device.batches.count(),
    })


@admin_only
@require_POST
def device_delete(request, pk):
    device = get_object_or_404(Device, pk=pk)
    n = device.readings.count()
    if n:   # deleting it would also delete its sensors, their raw values and their calibration
        messages.error(request, f"{device} has {_plural(n, 'reading')}, so it cannot be deleted. "
                                "Delete those readings first if you really want to remove it.")
        return redirect("monitor:device_edit", pk=pk)
    name = str(device)
    device.delete()
    messages.success(request, f"Box {name} was deleted.")
    return redirect("monitor:device")


# ======================= readings =======================
def _reading_stats(qs):
    """Counts, averages and ranges of the readings that match the filter (every page, not only this one)."""
    midnight = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    s = qs.order_by().aggregate(
        n=Count("id"), today=Count("id", filter=Q(ts__gte=midnight)), last=Max("ts"),
        lid_open=Count("id", filter=Q(door_open=True)), lid_known=Count("door_open"),
        **{f"{key}_{name}": fn(field) for key, field in (("temp", "temp_c"), ("hum", "humidity"), ("gas", "gas_index"))
           for name, fn in (("avg", Avg), ("min", Min), ("max", Max))},
    )
    s["lid_pct"] = s["lid_open"] / s["lid_known"] * 100 if s["lid_known"] else None
    return s


def reading_list(request):
    form = ReadingFilterForm(request.GET or None)
    qs = Reading.objects.select_related("batch", "device").order_by("-ts", "-id")
    if form.is_valid():
        d = form.cleaned_data
        if d["batch"]:
            qs = qs.filter(batch=d["batch"])
        if d["start"]:
            qs = qs.filter(ts__gte=d["start"])
        if d["end"]:   # the field has no seconds: include the whole minute
            qs = qs.filter(ts__lt=d["end"] + timedelta(minutes=1))
    params = request.GET.copy()
    params.pop("page", None)
    return render(request, "monitor/readings.html", {
        "page": "readings", "form": form, "readings": Paginator(qs, PAGE_SIZE).get_page(request.GET.get("page")),
        "qs": params.urlencode(), "filtered": bool(params), "batches": Batch.objects.all(),
        "stats": _reading_stats(qs),
    })


@admin_only
@require_POST
def reading_bulk(request):
    ids = [i for i in request.POST.getlist("ids") if i.isdigit()]
    readings = Reading.objects.filter(pk__in=ids)
    n = readings.count()
    action = request.POST.get("action")
    if not n:
        messages.error(request, "Select at least one reading.")
    elif action == "delete":
        readings.delete()
        messages.success(request, f"{_plural(n, 'reading')} deleted.")
    elif action == "move":
        target = Batch.objects.filter(pk=request.POST.get("target") or None).first() \
            if (request.POST.get("target") or "").isdigit() else None
        if target is None:
            messages.error(request, "Choose the batch to move the readings to.")
        else:
            readings.update(batch=target)
            messages.success(request, f"{_plural(n, 'reading')} moved to batch {target.code}.")
    else:
        messages.error(request, "Unknown action.")
    return _back(request, "monitor:readings")


# ======================= alerts =======================
@require_POST
def alert_reopen(request, pk):
    alert = get_object_or_404(Alert, pk=pk)
    alert.resolved, alert.resolved_at = False, None
    alert.save(update_fields=["resolved", "resolved_at"])
    messages.success(request, "Alert reopened.")
    return _back(request, "monitor:alerts")


@admin_only
@require_POST
def alert_delete(request, pk):
    get_object_or_404(Alert, pk=pk).delete()
    messages.success(request, "Alert deleted.")
    return _back(request, "monitor:alerts")


@admin_only
@require_POST
def alert_clear(request):
    """Delete every resolved alert; open ones stay."""
    resolved = Alert.objects.filter(resolved=True)
    n = resolved.count()
    resolved.delete()
    messages.success(request, f"{_plural(n, 'resolved alert')} deleted.")
    return _back(request, "monitor:alerts")
