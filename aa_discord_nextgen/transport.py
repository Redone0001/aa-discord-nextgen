from hashlib import sha256
from math import ceil, isfinite
from time import time

from django.core.cache import cache

from allianceauth.services.modules.discord.app_settings import (
    DISCORD_BOT_TOKEN,
    DISCORD_GUILD_ID,
)
from allianceauth.services.modules.discord.discord_client import DiscordClient
from allianceauth.services.modules.discord.discord_client.exceptions import (
    DiscordTooManyRequestsError,
)

from .models import SyncRoute

ROUTES = {"get": SyncRoute.MEMBER, "put": SyncRoute.ADD, "delete": SyncRoute.REMOVE}
FALLBACK_DELAY = 5


def seconds(value):
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return value if isfinite(value) and value > 0 else 0


def rate_limit_response(response):
    try:
        data = response.json()
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    delay = max(
        seconds(response.headers.get("Retry-After")), seconds(data.get("retry_after"))
    )
    global_limit = (
        response.headers.get("X-RateLimit-Global", "").lower() == "true"
        or response.headers.get("X-RateLimit-Scope") == "global"
        or data.get("global") is True
    )
    return delay or FALLBACK_DELAY, global_limit


def correct_native_backoff(client, response, uid):
    # Alliance Auth 5.7.1 expects milliseconds internally.
    delay, _ = rate_limit_response(response)
    duration = ceil(delay * 1000)
    client._redis_set_if_longer(
        client._KEY_GLOBAL_BACKOFF_UNTIL, "GLOBAL_API_BACKOFF", duration
    )
    raise DiscordTooManyRequestsError(retry_after=duration)


class RouteLimits:
    def __init__(self, token=DISCORD_BOT_TOKEN, guild_id=DISCORD_GUILD_ID):
        self.prefix = f"aa-discord:{sha256(token.encode()).hexdigest()[:16]}:{guild_id}"

    def bucket_key(self, route):
        bucket = cache.get(f"{self.prefix}:route:{route}")
        return f"bucket:{bucket}" if bucket else f"unmapped:{route}"

    def cooldown_key(self, key):
        return f"{self.prefix}:until:{key}"

    def cooldown(self, route):
        return max(
            cache.get(self.cooldown_key("global"), 0),
            cache.get(self.cooldown_key(self.bucket_key(route)), 0),
            cache.get(self.cooldown_key(f"unmapped:{route}"), 0),
        )

    def block(self, key, delay):
        key = self.cooldown_key(key)
        until = time() + delay
        if until > cache.get(key, 0):
            cache.set(key, until, timeout=ceil(delay) + 1)

    def observe(self, route, response):
        bucket = response.headers.get("X-RateLimit-Bucket")
        if bucket:
            bucket = sha256(bucket.encode()).hexdigest()
            cache.set(f"{self.prefix}:route:{route}", bucket, timeout=None)
        if response.status_code == 429:
            delay, global_limit = rate_limit_response(response)
            self.block("global" if global_limit else self.bucket_key(route), delay)
            return delay if global_limit else None
        if response.headers.get("X-RateLimit-Remaining") == "0":
            delay = seconds(response.headers.get("X-RateLimit-Reset-After"))
            if delay:
                self.block(self.bucket_key(route), delay)
        if response.status_code == 401:
            self.block("global", 300)
        return None


class BacklogClient(DiscordClient):
    def __init__(self):
        super().__init__(DISCORD_BOT_TOKEN, is_rate_limited=False)
        self.limits = RouteLimits()

    def _handle_new_api_backoff(self, response, uid):
        """The dispatcher handles 429 responses using their route and headers."""

    def _api_request(
        self, method, route, data=None, authorization=None, raise_for_status=True
    ):
        response = super()._api_request(
            method,
            route,
            data=data,
            authorization=authorization,
            raise_for_status=False,
        )
        global_delay = self.limits.observe(ROUTES[method], response)
        if global_delay:
            self._redis_set_if_longer(
                self._KEY_GLOBAL_BACKOFF_UNTIL,
                "GLOBAL_API_BACKOFF",
                ceil(global_delay * 1000),
            )
        if response.status_code == 429 or raise_for_status:
            response.raise_for_status()
        return response
