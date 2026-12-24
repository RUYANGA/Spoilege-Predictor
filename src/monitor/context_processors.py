from .models import Alert


ASSET_VERSION = "20"  # bump when CSS/JS change so browsers fetch the new files


def sidebar(request):
    """Open-alert count for the sidebar badge, plus the static asset version."""
    try:
        n = Alert.objects.filter(resolved=False).count()
    except Exception:  # before migrations have run
        n = 0
    return {"nav_open_alerts": n, "asset_v": ASSET_VERSION}
