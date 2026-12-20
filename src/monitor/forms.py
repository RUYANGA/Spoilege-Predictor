from django import forms

from .models import Batch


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
