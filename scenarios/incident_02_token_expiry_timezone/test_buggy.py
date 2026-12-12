import unittest
from datetime import datetime, timedelta, timezone

from buggy import is_token_valid

UTC = timezone.utc
WIB = timezone(timedelta(hours=7))  # Asia/Jakarta


class TestTokenExpiry(unittest.TestCase):
    def setUp(self):
        self.issued = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)

    def test_valid_within_ttl_same_tz(self):
        now = datetime(2026, 12, 12, 10, 30, tzinfo=UTC)
        self.assertTrue(is_token_valid(self.issued, 60, now))

    def test_valid_when_now_in_wib(self):
        # 17:30 WIB == 10:30 UTC, still inside the 60-minute TTL.
        now = datetime(2026, 12, 12, 17, 30, tzinfo=WIB)
        self.assertTrue(is_token_valid(self.issued, 60, now))

    def test_expired_when_now_in_wib(self):
        # 18:30 WIB == 11:30 UTC, past expiry.
        now = datetime(2026, 12, 12, 18, 30, tzinfo=WIB)
        self.assertFalse(is_token_valid(self.issued, 60, now))


if __name__ == "__main__":
    unittest.main()
