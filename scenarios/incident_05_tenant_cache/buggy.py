"""Per-tenant config cache (sample repo module)."""


class ConfigService:
    def __init__(self):
        self._cache = {}

    def get(self, tenant_id, key, loader):
        if key in self._cache:
            return self._cache[key]
        value = loader(tenant_id, key)
        self._cache[key] = value
        return value
