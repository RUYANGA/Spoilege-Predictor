import re

from django import forms
from django.utils import timezone

from . import sensors as sensor_lib
from .models import MIN_START_G, Batch, Device


class BatchForm(forms.ModelForm):
    class Meta:
        model = Batch
        fields = ["code", "produce", "device", "notes"]
        widgets = {
            "code": forms.TextInput(attrs={"placeholder": "e.g. D", "autocomplete": "off"}),
            "notes": forms.Textarea(attrs={"rows": 2, "placeholder": "Supplier, market, condition at arrival…"}),
        }
        labels = {"code": "Batch code", "device": "Storage box"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["device"].empty_label = "No box yet"

    def clean_code(self):
        code = self.cleaned_data["code"].strip()
        if Batch.objects.filter(code__iexact=code, status=Batch.Status.ACTIVE).exists():
            raise forms.ValidationError("An active batch already uses this code.")
        return code


class CalibrationForm(forms.Form):
    """Compare a sensor with a known reference. One point = offset, two points = gain + offset."""

    sensor = forms.ModelChoiceField(queryset=None, empty_label=None)
    reference_name = forms.CharField(
        max_length=160, label="Reference instrument / standard",
        widget=forms.TextInput(attrs={"placeholder": "e.g. Digital thermometer TP101 (±0.5 °C)"}))
    reference_1 = forms.FloatField(label="Reference value")
    reading_1 = forms.FloatField(
        label="Sensor reading", required=False,
        help_text="Leave empty to use the sensor's average of the last 60 s (uncorrected).")
    reference_2 = forms.FloatField(label="Reference value (2nd point)", required=False)
    reading_2 = forms.FloatField(label="Sensor reading (2nd point)", required=False)
    note = forms.CharField(max_length=255, required=False,
                           widget=forms.TextInput(attrs={"placeholder": "Conditions, e.g. room 24 °C, box closed"}))

    def __init__(self, *args, **kwargs):
        from .models import Sensor
        super().__init__(*args, **kwargs)
        self.fields["sensor"].queryset = Sensor.objects.exclude(kind=Sensor.Kind.DOOR)
        self.fields["sensor"].label_from_instance = lambda s: f"{s.sensor_id} · {s.quantity} ({s.unit})"

    def clean(self):
        data = super().clean()
        if (data.get("reference_2") is None) != (data.get("reading_2") is None):
            raise forms.ValidationError("For a second point, give both the reference value and the sensor reading.")
        return data


# ---------------- editing ----------------
# Lines the software keeps in a batch's notes (its fresh-gas baseline). Hidden while editing and
# always put back, because losing them would make the batch's gas index jump.
SYSTEM_NOTES = (sensor_lib.R0_NOTE, sensor_lib.LEGACY_V_NOTE)


def split_notes(notes):
    """Notes -> (what people wrote, the lines the software keeps)."""
    lines = (notes or "").splitlines()
    return ("\n".join(x for x in lines if not x.startswith(SYSTEM_NOTES)).strip(),
            [x for x in lines if x.startswith(SYSTEM_NOTES)])


def _when_widget(seconds=True):
    fmt, attrs = ("%Y-%m-%dT%H:%M:%S", {"step": "1"}) if seconds else ("%Y-%m-%dT%H:%M", {})
    return forms.DateTimeInput(format=fmt, attrs={"type": "datetime-local", **attrs})


class BatchEditForm(forms.ModelForm):
    class Meta:
        model = Batch
        fields = ["code", "produce", "device", "stored_at", "initial_weight_g", "spoiled_at", "notes"]
        widgets = {
            "code": forms.TextInput(attrs={"autocomplete": "off"}),
            "stored_at": _when_widget(), "spoiled_at": _when_widget(),
            "initial_weight_g": forms.NumberInput(attrs={"step": "0.1", "min": "0"}),
            "notes": forms.Textarea(attrs={"rows": 3, "placeholder": "Supplier, market, condition at arrival…"}),
        }
        labels = {"code": "Batch code", "device": "Storage box", "stored_at": "Stored since",
                  "initial_weight_g": "Starting weight (g)", "spoiled_at": "Real spoil time"}
        help_texts = {
            "initial_weight_g": "Weight loss of new readings is measured from this. Saved readings keep their value.",
            "spoiled_at": "From the daily photo. It is used to train the model.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["device"].empty_label = "No box yet"
        self.initial["notes"] = split_notes(self.instance.notes)[0]
        self.old_code = self.instance.code
        self.receiving = self.instance.is_receiving
        if self.instance.status == Batch.Status.SPOILED:
            self.fields["spoiled_at"].required = True
        else:
            del self.fields["spoiled_at"]

    def clean_code(self):
        code = self.cleaned_data["code"].strip()
        if code != self.old_code and self.receiving:
            raise forms.ValidationError("This batch is receiving data under its current code. "
                                        "Stop the USB reader and wait 3 minutes before renaming it.")
        if self.instance.is_active and Batch.objects.filter(
                code__iexact=code, status=Batch.Status.ACTIVE).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("An active batch already uses this code.")
        return code

    def clean_stored_at(self):
        value = self.cleaned_data["stored_at"]
        if "stored_at" in self.changed_data:
            if value > timezone.now():
                raise forms.ValidationError("This time is in the future.")
            first = self.instance.readings.order_by("ts").first()
            if first and value > first.ts:
                raise forms.ValidationError("This is after the batch's first reading "
                                            f"({timezone.localtime(first.ts):%d %b %Y, %H:%M}).")
        return value

    def clean_initial_weight_g(self):
        value = self.cleaned_data["initial_weight_g"]
        if "initial_weight_g" in self.changed_data and value is not None and value < MIN_START_G:
            raise forms.ValidationError(f"Enter at least {MIN_START_G} g, or leave it empty.")
        return value

    def clean(self):
        data = super().clean()
        spoiled, stored = data.get("spoiled_at"), data.get("stored_at")
        if spoiled and spoiled > timezone.now():
            self.add_error("spoiled_at", "This time is in the future.")
        elif spoiled and stored and spoiled <= stored:
            self.add_error("spoiled_at", "The batch cannot spoil before it was stored.")
        return data

    def save(self, commit=True):
        """Write only what was changed, so a reading saved at the same moment is never overwritten."""
        batch, changed = self.instance, list(self.changed_data)
        if "notes" in changed:
            kept = split_notes(Batch.objects.values_list("notes", flat=True).get(pk=batch.pk))[1]
            batch.notes = "\n".join(filter(None, [self.cleaned_data["notes"].strip(), *kept]))
        if "spoiled_at" in changed:   # days stored are counted until the real spoil time
            batch.closed_at = batch.spoiled_at
            changed.append("closed_at")
        if changed:
            batch.save(update_fields=changed)
        return batch


class DeviceForm(forms.ModelForm):
    class Meta:
        model = Device
        fields = ["device_id", "name", "location"]
        labels = {"device_id": "Device id"}
        widgets = {
            "device_id": forms.TextInput(attrs={"placeholder": "e.g. box-02", "autocomplete": "off"}),
            "name": forms.TextInput(attrs={"placeholder": "e.g. Market stall box"}),
            "location": forms.TextInput(attrs={"placeholder": "e.g. Kimironko market"}),
        }
        help_texts = {"device_id": "Must match DEVICE_ID in the ESP32 firmware."}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:   # the firmware and every sensor id are built on it
            self.fields["device_id"].disabled = True
            self.fields["device_id"].help_text = "Fixed: the firmware and the sensor ids use it."

    def clean_device_id(self):
        value = self.cleaned_data["device_id"].strip()
        if not self.instance.pk:
            if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
                raise forms.ValidationError("Use only letters, numbers, - and _.")
            if Device.objects.filter(device_id__iexact=value).exists():
                raise forms.ValidationError("A box with this id already exists.")
        return value

    def save(self, commit=True):
        if self.instance.pk:   # the reader updates "last seen" every 2 s: do not overwrite it
            self.instance.save(update_fields=["name", "location"])
            return self.instance
        return super().save(commit)


class ReadingFilterForm(forms.Form):
    batch = forms.ModelChoiceField(queryset=Batch.objects.all(), required=False, empty_label="All batches")
    start = forms.DateTimeField(required=False, label="From", widget=_when_widget(seconds=False))
    end = forms.DateTimeField(required=False, label="To", widget=_when_widget(seconds=False))
