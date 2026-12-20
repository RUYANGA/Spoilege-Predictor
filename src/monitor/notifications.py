"""Email notifications: every new alert is emailed to the active admins."""
import logging
import threading
from contextlib import contextmanager

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import EmailMultiAlternatives, get_connection
from django.db import transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

log = logging.getLogger(__name__)
_state = threading.local()

LEVEL_STYLE = {
    "critical": {"label": "Critical", "color": "#c8372d", "bg": "#fde8e6"},
    "warning": {"label": "Warning", "color": "#b86e00", "bg": "#fff3dc"},
    "info": {"label": "Info", "color": "#2f6fb3", "bg": "#e7f0fa"},
}
LEVEL_RANK = {"info": 0, "warning": 1, "critical": 2}


@contextmanager
def suppress_alert_emails():
    """Used while loading demo data, so seeding doesn't email everyone."""
    old = getattr(_state, "suppressed", False)
    _state.suppressed = True
    try:
        yield
    finally:
        _state.suppressed = old


def admin_recipients():
    """Active admins who have an email address."""
    User = get_user_model()
    return list(User.objects.filter(is_staff=True, is_active=True).exclude(email=""))


def _absolute(path):
    return settings.SITE_URL.rstrip("/") + path


def build_alert_email(alert, user=None, to=None):
    style = LEVEL_STYLE.get(alert.level, LEVEL_STYLE["info"])
    batch = alert.batch
    latest = batch.latest_reading() if batch else None
    prediction = None
    if batch and latest:
        from . import services  # avoid an import cycle
        prediction = services.predict(batch, latest)

    where = f"Batch {batch.code} ({batch.get_produce_display()})" if batch else "Storage box"
    subject = f"[{style['label']}] {alert.title} · {where}"
    ctx = {
        "alert": alert, "style": style, "batch": batch, "latest": latest, "prediction": prediction,
        "when": timezone.localtime(alert.created_at),
        "action_url": _absolute(reverse("monitor:batch_detail", args=[batch.pk]) if batch else reverse("monitor:alerts")),
        "action_label": f"Open batch {batch.code}" if batch else "View alerts",
        "alerts_url": _absolute(reverse("monitor:alerts")),
        "site_url": settings.SITE_URL,
        "name": (user.first_name or user.username) if user else None,
    }
    text = render_to_string("monitor/email/alert.txt", ctx)
    html = render_to_string("monitor/email/alert.html", ctx)
    msg = EmailMultiAlternatives(subject, text, settings.DEFAULT_FROM_EMAIL, to=[to or user.email])
    msg.attach_alternative(html, "text/html")
    return msg


def _send(alert_id):
    from .models import Alert
    try:
        alert = Alert.objects.select_related("batch").get(pk=alert_id)
        recipients = admin_recipients()
        if not recipients:
            log.info("Alert %s: no admin with an email address, nothing sent.", alert_id)
            return
        messages = [build_alert_email(alert, user=u) for u in recipients]
        with get_connection() as conn:
            conn.send_messages(messages)
        log.info("Alert %s emailed to %d admin(s).", alert_id, len(recipients))
    except Exception:  # never let email problems break the device API
        log.exception("Could not email alert %s", alert_id)


def notify_new_alert(alert):
    """Email the alert to admins after the database commit, in the background."""
    if getattr(_state, "suppressed", False) or not settings.ALERT_EMAILS_ENABLED:
        return
    if LEVEL_RANK.get(alert.level, 0) < LEVEL_RANK.get(settings.ALERT_EMAIL_MIN_LEVEL, 0):
        return

    def start():
        if settings.ALERT_EMAILS_SYNC:
            _send(alert.pk)
        else:
            threading.Thread(target=_send, args=(alert.pk,), daemon=True).start()

    transaction.on_commit(start)


def send_test_email(user):
    """A sample alert email, so admins can check the email settings."""
    from .models import Alert, Batch
    batch = Batch.objects.filter(status=Batch.Status.ACTIVE).first()
    sample = Alert(batch=batch, kind="test", level=Alert.Level.WARNING, title="Test alert",
                   message="This is a test email from Spoilage Predictor. If you can read it, alert emails work.",
                   created_at=timezone.now())
    msg = build_alert_email(sample, user=user)
    msg.subject = "[Test] " + msg.subject.split("] ", 1)[-1]
    msg.send()
