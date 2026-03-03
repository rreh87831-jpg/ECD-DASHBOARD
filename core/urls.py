from django.contrib.auth.views import LogoutView
from django.urls import path
from django.views.generic import RedirectView

from .views import UserLoginView, analytics_view, dashboard_view, register_view

urlpatterns = [
    path("", RedirectView.as_view(pattern_name="login", permanent=False), name="home"),
    path("login/", UserLoginView.as_view(), name="login"),
    path("register/", register_view, name="register"),
    path("dashboard/", dashboard_view, name="dashboard"),
    path("analytics/", analytics_view, name="analytics"),
    path("logout/", LogoutView.as_view(), name="logout"),
]
