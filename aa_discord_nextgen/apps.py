from django.apps import AppConfig
from django.core.exceptions import ImproperlyConfigured


class DiscordNextgenConfig(AppConfig):
    name = "aa_discord_nextgen"
    verbose_name = "Discord Role Sync"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        if not self.apps.is_installed("allianceauth.services.modules.discord"):
            raise ImproperlyConfigured(
                "Discord Role Sync requires the built-in Alliance Auth Discord app."
            )

        from .integration import install
        from .signals import connect

        install()
        connect()
