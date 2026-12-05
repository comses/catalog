# Production django settings for catalog
from .base import *

DEBUG = False

CSRF_COOKIE_SECURE = True
SESSION_COOKIE_SECURE = True

SENTRY_PUBLIC_DSN = os.environ.get("CATALOG_SENTRY_PUBLIC_DSN", SENTRY_PUBLIC_DSN)
ARCHIVE_ONLY = True
ROOT_URLCONF = "catalog.archive_urls"
EMAIL_BACKEND = "django.core.mail.backends.dummy.EmailBackend"
SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
MIDDLEWARE = tuple(m for m in MIDDLEWARE if m != "django_cas_ng.middleware.CASMiddleware")
ALLOWED_HOSTS = [os.environ.get("DOMAIN_NAME", "catalog.comses.net"), "localhost"]
