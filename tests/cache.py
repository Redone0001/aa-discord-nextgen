from django.core.cache.backends.locmem import LocMemCache
from redis import Redis


class TestRedis(Redis):
    def delete(self, *names):
        return 0

    def ping(self):
        return True

    def info(self):
        return {"redis_version": "8.0.0"}


class TestCache(LocMemCache):
    @property
    def client(self):
        return self

    def get_client(self, write=True):
        return TestRedis()

    def get_master_client(self):
        return self.get_client()
