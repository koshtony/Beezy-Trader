from django.urls import path

from . import views

urlpatterns = [
    path("", views.account, name="account"),
    path("stocks/", views.customise, name="customise"),
    path("register/", views.register, name="register"),
    path("activate/", views.activate, name="activate"),
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("forgot/", views.forgot, name="forgot"),
    path("reset/", views.reset, name="reset"),
    path("delete/", views.delete_account, name="delete-account"),
    path("passkeys/options/", views.passkey_options, name="passkey-options"),
    path("passkeys/register/", views.passkey_register, name="passkey-register"),
    path("passkeys/<int:pk>/delete/", views.passkey_delete, name="passkey-delete"),
    path("passkey-login/options/", views.passkey_login_options, name="passkey-login-options"),
    path("passkey-login/verify/", views.passkey_login_verify, name="passkey-login-verify"),
    path("watch/<str:ticker>/", views.watch_toggle, name="watch"),
    path("scope/", views.scope, name="scope"),
    path("portfolios/save/", views.portfolio_save, name="portfolio-save"),
    path("portfolios/<int:pk>/delete/", views.portfolio_delete, name="portfolio-delete"),
]
