from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import AuthenticationForm, UserCreationForm

User = get_user_model()


class LoginForm(AuthenticationForm):
    username = forms.CharField(widget=forms.TextInput(attrs={"autofocus": True, "autocomplete": "username"}))
    password = forms.CharField(widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}))
    # Same text for a wrong username and a wrong password, so it never reveals which accounts exist.
    error_messages = {
        **AuthenticationForm.error_messages,
        "invalid_login": "Incorrect username or password. Please try again.",
    }


class RegisterForm(UserCreationForm):
    first_name = forms.CharField(max_length=150, required=False, label="First name")
    last_name = forms.CharField(max_length=150, required=False, label="Last name")
    email = forms.EmailField(required=True)

    class Meta(UserCreationForm.Meta):
        model = User
        fields = ["username", "first_name", "last_name", "email"]

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError("An account with this email already exists.")
        return email


class ProfileForm(forms.ModelForm):
    email = forms.EmailField(required=True)

    class Meta:
        model = User
        fields = ["first_name", "last_name", "email"]

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        if User.objects.filter(email__iexact=email).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("Another account already uses this email.")
        return email



# ----------------------------------------------------------------------
# Admin user management
# ----------------------------------------------------------------------
ROLE_CHOICES = [
    ("user", "User · can view and manage batches and alerts"),
    ("admin", "Admin · everything, plus managing users"),
]


class _RoleMixin(forms.Form):
    role = forms.ChoiceField(choices=ROLE_CHOICES, widget=forms.RadioSelect, initial="user")
    is_active = forms.BooleanField(required=False, initial=True, label="Active",
                                   help_text="Inactive users cannot log in. Their history is kept.")

    def _apply_role(self, user):
        admin = self.cleaned_data.get("role") == "admin"
        user.is_staff = user.is_superuser = admin
        user.is_active = self.cleaned_data.get("is_active", False)

    def _clean_unique_email(self, exclude_pk=None):
        email = self.cleaned_data["email"].strip().lower()
        qs = User.objects.filter(email__iexact=email)
        if exclude_pk:
            qs = qs.exclude(pk=exclude_pk)
        if qs.exists():
            raise forms.ValidationError("Another account already uses this email.")
        return email


PLACEHOLDERS = {
    "username": "e.g. jmukamana", "first_name": "e.g. Jeanne", "last_name": "e.g. Mukamana",
    "email": "name@example.com",
}


def _decorate(form):
    for name, ph in PLACEHOLDERS.items():
        if name in form.fields:
            form.fields[name].widget.attrs.setdefault("placeholder", ph)
    if "username" in form.fields:
        form.fields["username"].help_text = "Used to log in. Letters, numbers and @ . + - _ only."
        form.fields["username"].widget.attrs.update({"autocomplete": "off", "spellcheck": "false"})
    if "email" in form.fields:
        form.fields["email"].widget.attrs["autocomplete"] = "off"
    for name in ("password1", "password2", "new_password1", "new_password2"):
        if name in form.fields:
            form.fields[name].widget.attrs["autocomplete"] = "new-password"


class AdminUserCreateForm(_RoleMixin, UserCreationForm):
    first_name = forms.CharField(max_length=150, required=False, label="First name")
    last_name = forms.CharField(max_length=150, required=False, label="Last name")
    email = forms.EmailField(required=True)

    class Meta(UserCreationForm.Meta):
        model = User
        fields = ["username", "first_name", "last_name", "email"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _decorate(self)
        self.fields["password2"].label = "Confirm password"

    def clean_email(self):
        return self._clean_unique_email()

    def save(self, commit=True):
        user = super().save(commit=False)
        self._apply_role(user)
        if commit:
            user.save()
        return user


class AdminUserEditForm(_RoleMixin, forms.ModelForm):
    email = forms.EmailField(required=True)

    class Meta:
        model = User
        fields = ["username", "first_name", "last_name", "email"]

    def __init__(self, *args, editor=None, **kwargs):
        super().__init__(*args, **kwargs)
        u = self.instance
        self.fields["role"].initial = "admin" if u.is_staff else "user"
        self.fields["is_active"].initial = u.is_active
        _decorate(self)
        self.is_self = editor is not None and editor.pk == u.pk
        if self.is_self:
            # Admins can't lock themselves out.
            for name in ("role", "is_active"):
                self.fields[name].disabled = True
                self.fields[name].help_text = "You can't change your own role or status."

    def clean_email(self):
        return self._clean_unique_email(exclude_pk=self.instance.pk)

    def clean(self):
        data = super().clean()
        u = self.instance
        losing_admin = u.is_staff and u.is_active and (data.get("role") != "admin" or not data.get("is_active"))
        if losing_admin and not User.objects.filter(is_staff=True, is_active=True).exclude(pk=u.pk).exists():
            raise forms.ValidationError("This is the last active admin. Make someone else an admin first.")
        return data

    def save(self, commit=True):
        user = super().save(commit=False)
        if not self.is_self:
            self._apply_role(user)
        if commit:
            user.save()
        return user
