from django.urls import path

from . import views

app_name = "monitor"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("batches/", views.batch_list, name="batches"),
    path("batches/<int:pk>/", views.batch_detail, name="batch_detail"),
    path("batches/<int:pk>/action/", views.batch_action, name="batch_action"),
    path("alerts/", views.alert_list, name="alerts"),
    path("alerts/<int:pk>/resolve/", views.alert_resolve, name="alert_resolve"),
    path("device/", views.device_page, name="device"),
    path("device/test-email/", views.alert_email_test, name="alert_email_test"),
    # JSON API
    path("api/readings/", views.api_readings, name="api_readings"),
    path("api/status/", views.api_status, name="api_status"),
    path("api/overview/", views.api_overview_series, name="api_overview"),
    path("api/batches/<int:pk>/series/", views.api_batch_series, name="api_batch_series"),
]
