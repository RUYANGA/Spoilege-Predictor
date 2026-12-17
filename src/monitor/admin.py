from django.contrib import admin

from .models import Alert, Batch, Device, Reading


@admin.register(Device)
class DeviceAdmin(admin.ModelAdmin):
    list_display = ("device_id", "name", "location", "last_seen", "last_ip", "records_received")
    search_fields = ("device_id", "name")


@admin.register(Batch)
class BatchAdmin(admin.ModelAdmin):
    list_display = ("code", "produce", "status", "device", "stored_at", "spoiled_at", "initial_weight_g")
    list_filter = ("status", "produce", "device")
    search_fields = ("code", "notes")


@admin.register(Reading)
class ReadingAdmin(admin.ModelAdmin):
    list_display = ("batch", "ts", "temp_c", "humidity", "gas_index", "weight_loss_pct", "door_class")
    list_filter = ("batch", "door_class")
    date_hierarchy = "ts"


@admin.register(Alert)
class AlertAdmin(admin.ModelAdmin):
    list_display = ("title", "level", "batch", "created_at", "resolved")
    list_filter = ("level", "resolved", "kind")
