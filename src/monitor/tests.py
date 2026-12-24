"""Create / edit / delete pages: permissions, and the protections around live data."""
import io
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import services
from .management.commands import read_serial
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

    # ---- scale ----
    def weigh(self, *raws):
        """20 s of frames with these raw weights, as the board sends them."""
        for raw in (raws * 10)[:10]:
            reading, _r = services.ingest_reading({
                "device_id": "box-01", "batch_id": "A", "cal": {"tare": 1431, "scale": 0, "r0": 0, "w0": 0},
                "sensors": {"box-01/dht22-t": 250, "box-01/dht22-h": 600, "box-01/mq135": 500, "box-01/hx711": raw}})
        return reading

    def test_scale_can_be_calibrated_again_when_out_of_range(self):
        Sensor.objects.create(sensor_id="box-01/hx711", device=self.box, kind="weight", raw_tare=-26218, raw_scale=8.812)
        self.assertIsNone(self.weigh(60000).weight_g)                  # 9,784 g: rejected
        self.assertContains(self.client.get(reverse("monitor:sensors")), "needs calibrating again")
        self.assertContains(self.client.get(reverse("monitor:batch_detail", args=[self.old.pk])), "Needs calibration")
        self.assertIn("Calibrate again", self.client.get(reverse("monitor:api_status")).content.decode())
        self.post("sensors", action="scale_zero")
        self.weigh(275000)                                             # 500 g, far out of the old range
        self.post("sensors", action="scale_span", mass="500")
        self.assertAlmostEqual(self.weigh(189000).weight_g, 300, delta=1)
        self.post("sensors", action="scale_start")
        self.assertEqual(self.weigh(189000).weight_loss_pct, 0)

    def test_scale_refuses_a_dead_signal(self):
        Sensor.objects.create(sensor_id="box-01/hx711", device=self.box, kind="weight")
        self.weigh(0)
        self.assertContains(self.client.get(reverse("monitor:batch_detail", args=[self.old.pk])), "Sensor fault")
        self.post("sensors", action="scale_zero")
        self.assertIsNone(Sensor.objects.get(sensor_id="box-01/hx711").raw_tare)

    def test_starting_weight_must_be_real(self):
        Sensor.objects.create(sensor_id="box-01/hx711", device=self.box, kind="weight", raw_tare=62593, raw_scale=8.812)
        self.weigh(62452)                                              # empty tray: -16 g
        self.assertContains(self.post("sensors", action="scale_start"), "no produce on it")
        self.old.refresh_from_db()
        self.assertIsNone(self.old.initial_weight_g)
        Batch.objects.filter(pk=self.old.pk).update(initial_weight_g=-16)   # saved before this check existed
        self.assertEqual(self.weigh(82350).weight_loss_pct, 0)
        page = self.client.get(reverse("monitor:batch_detail", args=[self.old.pk]))
        self.assertContains(page, "Start weight not set")
        Batch.objects.filter(pk=self.old.pk).update(initial_weight_g=500)
        empty = self.weigh(62452)                                      # produce taken off: not a loss
        self.assertEqual((empty.weight_loss_pct, empty.weight_loss_g), (0, None))
        self.assertContains(self.client.get(reverse("monitor:batch_detail", args=[self.old.pk])), "Tray empty")

    def test_weight_loss_is_shown_in_grams(self):
        Batch.objects.filter(pk=self.old.pk).update(initial_weight_g=500)
        services.ingest_reading({"batch_id": "A", "device_id": "box-01", "temp_c": 24, "humidity": 61,
                                 "gas_index": 1.0, "weight_g": 485})
        self.assertContains(self.client.get(reverse("monitor:batch_detail", args=[self.old.pk])), "15.0<small> g</small>")
        self.assertEqual(self.client.get(reverse("monitor:api_status")).json()["batches"][0]["weight_loss_g"], 15)
        series = self.client.get(reverse("monitor:api_batch_series", args=[self.old.pk])).json()
        self.assertEqual((series["weight_loss_g"], series["loss_limits_g"]), ([None, 15], [10, 25]))
        rows = b"".join(self.client.get(reverse("monitor:sensor_export")).streaming_content).decode().splitlines()
        self.assertIn("485.0,15.0,3.0,", rows[-1])
        self.assertEqual(self.client.get(reverse("monitor:dashboard")).status_code, 200)

    def test_alert_email_shows_grams(self):
        from django.template.loader import render_to_string
        self.old.initial_weight_g, self.reading.weight_g = 500, 480
        self.reading.batch = self.old
        for name in ("alert.txt", "alert.html"):
            self.assertIn("20.0 g", render_to_string(f"monitor/email/{name}", {"latest": self.reading, "batch": self.old}))

    def test_zero_and_span_need_a_steady_signal(self):
        hx = Sensor.objects.create(sensor_id="box-01/hx711", device=self.box, kind="weight")
        self.weigh(93824, 97637, 95224, 94422, 96578)                  # weight on and still moving
        self.assertContains(self.post("sensors", action="scale_zero"), "not steady yet")
        self.weigh(61141, 61171)
        self.post("sensors", action="scale_zero")
        self.weigh(61900, 63900, 62900, 61000)                         # change no bigger than the noise
        self.assertContains(self.post("sensors", action="scale_span", mass="500"), "not clear enough")
        self.weigh(95500, 95900)
        self.post("sensors", action="scale_span", mass="500")
        hx.refresh_from_db()
        self.assertAlmostEqual(hx.raw_scale, 69, delta=1)

    def test_span_is_required_after_a_new_zero(self):
        Sensor.objects.create(sensor_id="box-01/hx711", device=self.box, kind="weight", raw_tare=94810, raw_scale=3.536,
                              calibrated_at=self.now)
        step = lambda: self.client.get(reverse("monitor:sensors")).context["scale"]["step"]
        self.assertEqual(step(), 3)
        self.weigh(61442, 61453)
        self.post("sensors", action="scale_zero")
        self.assertEqual(step(), 2)
        self.weigh(95500)
        self.assertContains(self.post("sensors", action="scale_start"), "Step 2 is missing")
        self.post("sensors", action="scale_span", mass="500")
        self.assertEqual(step(), 3)
        self.post("sensors", action="scale_start")
        self.old.refresh_from_db()
        self.assertAlmostEqual(self.old.initial_weight_g, 500, delta=1)

    def test_empty_tray_shows_exactly_zero(self):
        hx = Sensor.objects.create(sensor_id="box-01/hx711", device=self.box, kind="weight", raw_tare=61285, raw_scale=3.536)
        self.assertEqual(self.weigh(61298).weight_g, 0)                # was 3.7 g
        self.assertEqual(self.client.get(reverse("monitor:sensors")).context["scale"]["grams"], 0)
        Sensor.objects.filter(pk=hx.pk).update(raw_scale=70)
        self.assertEqual([self.weigh(61285 + 70 * g).weight_g for g in (-3, 4, 25, 500)], [0, 0, 25, 500])

    # ---- USB reader defaults ----
    def test_reader_picks_the_batch_used_last(self):
        choose = read_serial.choose_batch
        self.assertEqual(choose(None, None, "box-01"), ("A", "tomato"))
        newer = self.batch("M")
        Batch.objects.filter(pk=newer.pk).update(produce="mango")
        self.assertEqual(choose(None, None, "box-01"), ("A", "tomato"))    # M has no readings yet
        self.read(newer)
        self.assertEqual(choose(None, None, "box-01"), ("M", "mango"))
        self.assertEqual(choose("A", "banana", "box-01"), ("A", "tomato"))
        self.assertEqual(choose("Z", "banana", "box-01"), ("Z", "banana"))
        Batch.objects.update(status="sold")
        self.assertEqual(choose(None, None, "box-01"), ("A", "tomato"))    # starts a new batch A


class UsbReaderTests(SimpleTestCase):
    """The reader must start the ESP32 cleanly, and wake a silent board."""

    class Port:
        def __init__(self):
            object.__setattr__(self, "log", [])

        def __setattr__(self, key, value):
            self.log.append((key, value))

        def open(self):
            self.log.append("open")

    def test_board_is_started_cleanly_when_the_port_opens(self):
        port = read_serial.open_port(SimpleNamespace(Serial=self.Port), "/dev/x", 115200)
        opened = port.log.index("open")
        self.assertLess(port.log.index(("dtr", False)), opened)
        self.assertLess(port.log.index(("rts", False)), opened)
        self.assertEqual(port.log[opened + 1:], [("dtr", False), ("rts", True), ("rts", False)])

    def test_failing_usb_link_waits_instead_of_crashing(self):
        cmd = read_serial.Command(stdout=io.StringIO())
        cmd.opts = {"port": "/dev/x", "baud": 115200}
        serial = SimpleNamespace(SerialException=type("SerialException", (IOError,), {}))
        failures = [OSError(71, "Protocol error"), serial.SerialException(5, "could not open port"), "conn"]
        with mock.patch.object(read_serial, "open_port", side_effect=failures), mock.patch.object(read_serial.time, "sleep"):
            self.assertEqual(cmd._open(serial), ("conn", "/dev/x"))
        out = cmd.stdout.getvalue()
        self.assertEqual(out.count("does not answer over USB"), 1)      # said once
        self.assertIn("Reconnected on /dev/x", out)

    def test_silent_board_is_reset_once_per_period(self):
        cmd = read_serial.Command(stdout=io.StringIO())
        cmd.conn, cmd.last_heard = self.Port(), 0
        serial = SimpleNamespace(SerialException=IOError)
        with mock.patch.object(read_serial, "time") as clock:
            for now, raw in ((19, b""), (20, b"x"), (39, b""), (41, b""), (42, b"")):
                clock.monotonic.return_value = now
                cmd._check_silence(serial, raw)
        self.assertEqual(cmd.conn.log, [("dtr", False), ("rts", True), ("rts", False)])
        self.assertIn("resetting it", cmd.stdout.getvalue())
