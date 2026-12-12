import unittest

from buggy import ConfigService


class TestTenantCache(unittest.TestCase):
    def test_tenants_do_not_share_cached_config(self):
        svc = ConfigService()
        loader = lambda tenant, key: f"{tenant}:{key}:value"
        self.assertEqual(svc.get("acme", "theme", loader), "acme:theme:value")
        self.assertEqual(svc.get("globex", "theme", loader), "globex:theme:value")

    def test_same_tenant_is_cached(self):
        svc = ConfigService()
        calls = []

        def loader(tenant, key):
            calls.append((tenant, key))
            return "v"

        svc.get("acme", "theme", loader)
        svc.get("acme", "theme", loader)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
