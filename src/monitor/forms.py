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
