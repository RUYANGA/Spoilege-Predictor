from datetime import timedelta

from django.contrib import messages
from django.contrib.auth import get_user_model, login, update_session_auth_hash
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import user_passes_test
from django.contrib.auth.forms import PasswordChangeForm, SetPasswordForm
from django.core.paginator import Paginator
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from .forms import AdminUserCreateForm, AdminUserEditForm, LoginForm, ProfileForm, RegisterForm

User = get_user_model()
admin_required = user_passes_test(lambda u: u.is_active and u.is_staff, login_url="monitor:dashboard")


# ======================= self-service =======================
class LoginView(auth_views.LoginView):
    template_name = "accounts/login.html"
    authentication_form = LoginForm
    redirect_authenticated_user = True


def register(request):
    if request.user.is_authenticated:
        return redirect("monitor:dashboard")
    if request.method == "POST":
        form = RegisterForm(request.POST)
        if form.is_valid():
            user = form.save(commit=False)
            # The very first account becomes the admin, so someone can manage users.
            if not User.objects.filter(is_staff=True).exists():
                user.is_staff = True
                user.is_superuser = True
            user.save()
            login(request, user)
            note = " You are the first user, so you are the admin." if user.is_staff else ""
            messages.success(request, f"Welcome, {user.get_short_name() or user.username}!{note}")
            return redirect("monitor:dashboard")
    else:
        form = RegisterForm()
    return render(request, "accounts/register.html", {"form": form})


def profile(request):
    profile_form = ProfileForm(instance=request.user)
    password_form = PasswordChangeForm(request.user)
    if request.method == "POST":
        if request.POST.get("form") == "password":
            password_form = PasswordChangeForm(request.user, request.POST)
            if password_form.is_valid():
                user = password_form.save()
                update_session_auth_hash(request, user)  # stay logged in
                messages.success(request, "Password changed.")
                return redirect("accounts:profile")
        else:
            profile_form = ProfileForm(request.POST, instance=request.user)
            if profile_form.is_valid():
                profile_form.save()
                messages.success(request, "Profile saved.")
                return redirect("accounts:profile")
    return render(request, "accounts/profile.html", {
        "page": "profile", "profile_form": profile_form, "password_form": password_form,
    })


# ======================= admin: user management =======================
SORTS = {
    "name": ("first_name", "last_name", "username"), "-name": ("-first_name", "-last_name", "-username"),
    "joined": ("date_joined",), "-joined": ("-date_joined",),
    "login": ("last_login",), "-login": ("-last_login",),
    "role": ("-is_staff", "username"), "-role": ("is_staff", "username"),
}
FILTERS = {
    "all": Q(),
    "admins": Q(is_staff=True),
    "users": Q(is_staff=False),
    "active": Q(is_active=True),
    "inactive": Q(is_active=False),
}


def _back_to(request, fallback="accounts:users"):
    nxt = request.POST.get("next", "")
    if url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(nxt)
    return redirect(fallback)


def _active_admins_excluding(pks):
    return User.objects.filter(is_staff=True, is_active=True).exclude(pk__in=pks).count()


@admin_required
def user_list(request):
    q = request.GET.get("q", "").strip()
    show = request.GET.get("show", "all")
    sort = request.GET.get("sort", "role")
    users = User.objects.filter(FILTERS.get(show, Q()))
    if q:
        users = users.filter(Q(username__icontains=q) | Q(email__icontains=q)
                             | Q(first_name__icontains=q) | Q(last_name__icontains=q))
    users = users.order_by(*SORTS.get(sort, SORTS["role"]))
    page = Paginator(users, 15).get_page(request.GET.get("page"))

    week_ago = timezone.now() - timedelta(days=7)
    stats = {
        "total": User.objects.count(),
        "admins": User.objects.filter(is_staff=True).count(),
        "active_week": User.objects.filter(last_login__gte=week_ago).count(),
        "inactive": User.objects.filter(is_active=False).count(),
    }
    counts = {k: User.objects.filter(v).count() for k, v in FILTERS.items()}
    params = request.GET.copy()
    params.pop("page", None)
    return render(request, "accounts/users.html", {
        "page": "users", "users": page, "q": q, "show": show, "sort": sort,
        "stats": stats, "counts": counts, "qs": params.urlencode(),
    })


@admin_required
def user_create(request):
    form = AdminUserCreateForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        messages.success(request, f"User {user.username} created. Share the password with them securely.")
        return redirect("accounts:users")
    return render(request, "accounts/user_form.html", {"page": "users", "form": form, "creating": True})


@admin_required
def user_edit(request, pk):
    target = get_object_or_404(User, pk=pk)
    form = AdminUserEditForm(instance=target, editor=request.user)
    pw_form = SetPasswordForm(target)
    if request.method == "POST":
        if request.POST.get("form") == "password":
            pw_form = SetPasswordForm(target, request.POST)
            if pw_form.is_valid():
                pw_form.save()
                if target == request.user:
                    update_session_auth_hash(request, target)
                messages.success(request, f"Password for {target.username} was reset.")
                return redirect("accounts:user_edit", pk=pk)
        else:
            form = AdminUserEditForm(request.POST, instance=target, editor=request.user)
            if form.is_valid():
                form.save()
                messages.success(request, f"Changes to {target.username} saved.")
                return redirect("accounts:users")
    return render(request, "accounts/user_form.html", {
        "page": "users", "form": form, "pw_form": pw_form, "target": target, "creating": False,
        "is_self": target == request.user,
    })


def _apply(request, action, targets):
    """Run one action on a list of users. Returns (changed, skipped_reason)."""
    targets = [u for u in targets if u.pk != request.user.pk]
    if not targets:
        return 0, "You can't change your own account here. Use My profile."
    pks = [u.pk for u in targets]
    if action in ("demote", "deactivate", "delete") and \
            any(u.is_staff and u.is_active for u in targets) and _active_admins_excluding(pks) == 0:
        return 0, "There must be at least one active admin."

    for u in targets:
        if action == "promote":
            u.is_staff = u.is_superuser = True
        elif action == "demote":
            u.is_staff = u.is_superuser = False
        elif action == "activate":
            u.is_active = True
        elif action == "deactivate":
            u.is_active = False
        elif action == "delete":
            u.delete()
            continue
        else:
            return 0, "Unknown action."
        u.save()
    return len(targets), None


ACTION_DONE = {
    "promote": "made admin", "demote": "changed to regular user", "activate": "activated",
    "deactivate": "deactivated", "delete": "deleted",
}


@admin_required
@require_POST
def user_action(request, pk):
    target = get_object_or_404(User, pk=pk)
    action = request.POST.get("action")
    name = target.username
    n, err = _apply(request, action, [target])
    if err:
        messages.error(request, err)
    else:
        messages.success(request, f"{name} {ACTION_DONE[action]}.")
    if action == "delete":
        return redirect("accounts:users")
    return _back_to(request)


@admin_required
@require_POST
def user_bulk(request):
    action = request.POST.get("action")
    ids = request.POST.getlist("ids")
    targets = list(User.objects.filter(pk__in=ids))
    if not targets:
        messages.error(request, "Select at least one user.")
    else:
        skipped_self = any(u.pk == request.user.pk for u in targets)
        n, err = _apply(request, action, targets)
        if err:
            messages.error(request, err)
        else:
            extra = " Your own account was skipped." if skipped_self else ""
            messages.success(request, f"{n} user{'s' if n != 1 else ''} {ACTION_DONE[action]}.{extra}")
    return _back_to(request)
