from django.contrib.auth import views as auth_views
from django.urls import path

from . import views

app_name = "accounts"

urlpatterns = [
    path("login/", views.LoginView.as_view(), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("register/", views.register, name="register"),
    path("profile/", views.profile, name="profile"),
    # admin: user management
    path("users/", views.user_list, name="users"),
    path("users/new/", views.user_create, name="user_create"),
    path("users/bulk/", views.user_bulk, name="user_bulk"),
    path("users/<int:pk>/", views.user_edit, name="user_edit"),
    path("users/<int:pk>/action/", views.user_action, name="user_action"),
]
