"""Create / edit / delete pages: permissions, and the protections around live data."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import services
from .models import Alert, Batch, Device, Measurement, Reading, Sensor

NOTES = "usb_gas_baseline_v=0.393\ngas_r0_kohm=73.969"


@override_settings(ALERT_EMAILS_ENABLED=False)
class CrudTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_user("boss", is_staff=True)
        self.user = User.objects.create_user("worker")
        self.now = timezone.now()
        self.box = Device.objects.create(device_id="box-01")
        self.old = self.batch("A", NOTES)
        self.reading = self.read(self.old, hours=5)
        self.client.force_login(self.admin)

    def batch(self, code, notes="", **kw):
        return Batch.objects.create(code=code, produce="tomato", device=self.box, notes=notes,
                                    stored_at=self.now - timedelta(days=2), **kw)

    def read(self, batch, hours=0.0):
        r = Reading.objects.create(batch=batch, device=self.box, ts=self.now - timedelta(hours=hours),
                                   temp_c=25, humidity=60, gas_index=1.1)
        sensor, _ = Sensor.objects.get_or_create(sensor_id="box-01/mq135", device=self.box, kind="gas")
        Measurement.objects.create(reading=r, sensor=sensor, raw=500)
        return r

    def post(self, view, /, *args, **data):
        return self.client.post(reverse(f"monitor:{view}", args=args), data, follow=True)

    def edit(self, batch, **changes):
        data = {"code": batch.code, "produce": batch.produce, "device": self.box.pk, "notes": "",
                "stored_at": timezone.localtime(batch.stored_at).strftime("%Y-%m-%dT%H:%M:%S"), **changes}
        r = self.post("batch_edit", batch.pk, **data)
        batch.refresh_from_db()
        return r

    # ---- pages ----
    def test_pages_open_for_both_roles(self):
        Alert.objects.create(batch=self.old, kind="x", title="T", message="M", resolved=True)
        urls = [reverse("monitor:batch_edit", args=[self.old.pk]), reverse("monitor:batch_detail", args=[self.old.pk])]
        urls += [reverse(f"monitor:{n}") for n in ("batches", "readings", "device")] + [reverse("monitor:alerts") + "?show=all"]
        for who in (self.admin, self.user):
            self.client.force_login(who)
            for url in urls:
                r = self.client.get(url)
                self.assertEqual(r.status_code, 200, url)
                if "/edit/" in url or "alerts" in url:
                    self.assertEqual("btn-danger" in r.content.decode() or "danger-zone" in r.content.decode(),
                                     who == self.admin, url)
        self.client.force_login(self.admin)
        for url in (reverse("monitor:device_create"), reverse("monitor:device_edit", args=[self.box.pk])):
            self.assertEqual(self.client.get(url).status_code, 200)

    def test_users_cannot_delete_or_manage_boxes(self):
        alert = Alert.objects.create(kind="x", title="T", message="M", resolved=True)
        self.client.force_login(self.user)
        self.post("batch_delete", self.old.pk)
        self.post("reading_bulk", action="delete", ids=[self.reading.pk])
        self.post("alert_delete", alert.pk)
        self.post("alert_clear")
        self.post("device_create", device_id="box-09")
        self.post("device_edit", self.box.pk, name="Hacked")
        self.box.refresh_from_db()
        self.assertEqual((Batch.objects.count(), Reading.objects.count(), Alert.objects.count(),
                          Device.objects.count(), self.box.name), (1, 1, 1, 1, ""))

    def test_get_never_deletes(self):
        self.assertEqual(self.client.get(reverse("monitor:batch_delete", args=[self.old.pk])).status_code, 405)

    # ---- batches ----
    def test_edit_keeps_gas_baseline(self):
        self.assertNotContains(self.client.get(reverse("monitor:batch_edit", args=[self.old.pk])), "gas_r0_kohm")
        self.edit(self.old, code="A2", produce="mango", notes="From Kimironko", initial_weight_g="500")
        self.assertEqual((self.old.code, self.old.produce, self.old.initial_weight_g), ("A2", "mango", 500))
        self.assertEqual(self.old.notes, "From Kimironko\n" + NOTES)

    def test_edit_validation(self):
        self.batch("B")
        future = timezone.localtime(self.now + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S")
        late = timezone.localtime(self.now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")
        for bad in ({"code": "b"}, {"stored_at": future}, {"stored_at": late}, {"initial_weight_g": "-5"}):
            r = self.edit(self.old, **bad)
            self.assertContains(r, "Please fix the highlighted fields", msg_prefix=str(bad))
        self.assertEqual(self.old.code, "A")

    def test_spoil_time_can_be_corrected(self):
        self.old.status, self.old.spoiled_at, self.old.closed_at = "spoiled", self.now, self.now
        self.old.save()
        real = self.now - timedelta(hours=10)
        self.edit(self.old, spoiled_at=timezone.localtime(real).strftime("%Y-%m-%dT%H:%M:%S"))
        self.assertEqual(self.old.spoiled_at, real.replace(microsecond=0))
        self.assertEqual(self.old.closed_at, self.old.spoiled_at)

    def test_live_batch_is_protected(self):
        live = self.batch("L")
        self.read(live)
        self.edit(live, code="L2")
        self.post("batch_delete", live.pk)
        live.refresh_from_db()
        self.assertEqual(live.code, "L")
        self.edit(live, notes="still editable")
        self.assertEqual(live.notes, "still editable")

    def test_delete_batch_removes_only_its_data(self):
        other = self.batch("B")
        self.read(other, hours=5)
        self.post("batch_delete", self.old.pk)
        self.assertEqual(list(Batch.objects.all()), [other])
        self.assertEqual((Reading.objects.count(), Measurement.objects.count(), Sensor.objects.count()), (1, 1, 1))

    # ---- readings ----
    def test_filter_move_and_delete_readings(self):
        other = self.batch("B")
        r2 = self.read(other, hours=1)
        page = lambda q: list(self.client.get(reverse("monitor:readings") + q).context["readings"])
        self.assertEqual(page(f"?batch={other.pk}"), [r2])
        minute = timezone.localtime(r2.ts).strftime("%Y-%m-%dT%H:%M")
        self.assertEqual(page(f"?start={minute}&end={minute}"), [r2])
        self.assertEqual(self.client.get(reverse("monitor:readings") + "?batch=zz&start=bad&page=x").status_code, 200)
        self.post("reading_bulk", action="move", ids=[self.reading.pk], target=other.pk)
        self.assertEqual(other.readings.count(), 2)
        self.post("reading_bulk", action="move", ids=[self.reading.pk], target="")
        self.assertEqual(other.readings.count(), 2)
        self.post("reading_bulk", action="delete", ids=[r2.pk, "junk"])
        self.assertEqual(list(Reading.objects.all()), [self.reading])
        self.assertEqual(Measurement.objects.count(), 1)

    # ---- boxes ----
    def test_box_crud(self):
        self.post("device_create", device_id="box-02", name="Second")
        for bad in ("BOX-02", "a/b", ""):
            self.post("device_create", device_id=bad)
        self.assertEqual(Device.objects.count(), 2)
        box = Device.objects.get(device_id="box-02")
        self.post("device_edit", box.pk, device_id="changed", name="New", location="Kigali")
        box.refresh_from_db()
        self.assertEqual((box.device_id, box.name, box.location), ("box-02", "New", "Kigali"))
        self.post("device_delete", box.pk)
        self.post("device_delete", self.box.pk)   # has readings: refused
        self.assertEqual(list(Device.objects.all()), [self.box])

    # ---- alerts ----
    def test_alert_reopen_delete_clear(self):
        a, b, c = (Alert.objects.create(kind=k, title=k, message=k, resolved=k != "c") for k in "abc")
        self.post("alert_reopen", a.pk)
        self.post("alert_clear")
        self.assertEqual(set(Alert.objects.all()), {a, c})
        self.post("alert_delete", c.pk, next="https://evil.example/")
        self.assertEqual(list(Alert.objects.all()), [a])

    def test_next_never_leaves_the_site(self):
        r = self.client.post(reverse("monitor:alert_clear"), {"next": "https://evil.example/"})
        self.assertEqual(r.url, reverse("monitor:alerts"))

    def test_sensor_data_still_saved(self):
        reading, _ = services.ingest_reading({"batch_id": "A", "device_id": "box-01", "temp_c": 24,
                                              "humidity": 61, "gas_index": 1.0})
        self.assertEqual(reading.batch, self.old)
