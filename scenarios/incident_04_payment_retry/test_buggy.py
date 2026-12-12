import unittest

from buggy import PaymentProcessor


class TestPaymentRetry(unittest.TestCase):
    def test_retry_same_key_charges_once(self):
        p = PaymentProcessor()
        first = p.charge(1500, "order-42")
        retry = p.charge(1500, "order-42")  # network retry, same key
        self.assertEqual(retry["id"], first["id"])
        self.assertEqual(len(p.charges), 1)

    def test_different_key_charges_again(self):
        p = PaymentProcessor()
        p.charge(1500, "order-42")
        p.charge(1500, "order-43")
        self.assertEqual(len(p.charges), 2)


if __name__ == "__main__":
    unittest.main()
