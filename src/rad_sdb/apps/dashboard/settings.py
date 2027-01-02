"""Django settings for the thin UDIP dashboard (no direct metadata DB writes)."""

from __future__ import annotations

import os
import secrets
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

SECRET_KEY = os.environ.get("UDB_DASHBOARD_SECRET_KEY") or secrets.token_urlsafe(32)
DEBUG = os.environ.get("UDB_DASHBOARD_DEBUG", "0") == "1"
_raw_hosts = os.environ.get("UDB_DASHBOARD_ALLOWED_HOSTS", "")
ALLOWED_HOSTS = (
    [h.strip() for h in _raw_hosts.split(",") if h.strip()]
    if _raw_hosts.strip()
    else ["127.0.0.1", "localhost", "testserver"]
)

INSTALLED_APPS = [
    "django.contrib.staticfiles",
    "django.contrib.sessions",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
]

SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
DATA_UPLOAD_MAX_NUMBER_FIELDS = 25000

ROOT_URLCONF = "rad_sdb.apps.dashboard.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [str(BASE_DIR / "templates")],
        "APP_DIRS": False,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
            ],
        },
    }
]

WSGI_APPLICATION = "rad_sdb.apps.dashboard.wsgi.application"
DATABASES: dict[str, dict[str, str]] = {}
STATIC_URL = "/static/"
STATICFILES_DIRS = [str(BASE_DIR / "static")]

UDB_API_URL = os.environ.get("UDB_API_URL", "http://127.0.0.1:8000")
UDB_API_TOKEN = os.environ.get("UDB_API_TOKEN") or None
UDB_WORKSPACE_ID = os.environ.get("UDB_WORKSPACE_ID") or None
