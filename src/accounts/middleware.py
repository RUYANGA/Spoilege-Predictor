from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse

# Paths anyone can open without logging in.
# /api/readings/ is protected by the device's X-API-KEY instead of a login.
PUBLIC_PREFIXES = ("/accounts/login/", "/accounts/register/", "/api/readings/")


class LoginRequiredMiddleware:
    """Every page needs a logged-in user, except login, register, static files and the ESP32 endpoint."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path_info
        public = path.startswith(PUBLIC_PREFIXES) or path.startswith("/" + settings.STATIC_URL.lstrip("/"))
        if not public and not request.user.is_authenticated:
            if path.startswith("/api/"):
                return JsonResponse({"ok": False, "error": "Login required"}, status=401)
            return redirect(f"{reverse('accounts:login')}?next={request.get_full_path()}")
        return self.get_response(request)
