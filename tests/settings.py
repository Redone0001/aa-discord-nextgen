from celery import current_app

from allianceauth.project_template.project_name.settings.base import *  # noqa: F403

INSTALLED_APPS = [
    *INSTALLED_APPS,  # noqa: F405
    "allianceauth.services.modules.discord",
    "aa_discord_nextgen",
]
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
CACHES = {"default": {"BACKEND": "tests.cache.TestCache"}}
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}
STATICFILES_DIRS = []
LOGGING = {"version": 1, "disable_existing_loggers": False}
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
SITE_URL = "http://testserver"
CSRF_TRUSTED_ORIGINS = [SITE_URL]
ESI_SSO_CLIENT_ID = "test-client"
ESI_SSO_CLIENT_SECRET = "test-secret"
ESI_SSO_CALLBACK_URL = f"{SITE_URL}/sso/callback"
ESI_USER_CONTACT_EMAIL = "admin@example.test"
DISCORD_BOT_TOKEN = "test-bot-token"
DISCORD_GUILD_ID = "100"

current_app.conf.update(broker_url="memory://")
