from django.conf import settings


def debug(context):
    return {"DEBUG": settings.DEBUG}


def sentry(context):
    """Expose optional browser Sentry configuration to templates."""
    return {
        "sentry_dsn": getattr(settings, "SENTRY_DSN", ""),
        "sentry_environment": getattr(settings, "SENTRY_ENVIRONMENT", "development"),
        "release_version": getattr(settings, "RELEASE_VERSION", ""),
    }
