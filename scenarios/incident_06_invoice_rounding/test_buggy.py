import unittest

from buggy import invoice_total_cents


class TestInvoiceRounding(unittest.TestCase):
    def test_single_item_cents(self):
        self.assertEqual(invoice_total_cents([(0.29, 1)]), 29)

    def test_quantity_total(self):
        self.assertEqual(invoice_total_cents([(19.99, 3)]), 5997)

    def test_mixed_lines(self):
        self.assertEqual(invoice_total_cents([(2.675, 2), (0.10, 1)]), 545)


if __name__ == "__main__":
    unittest.main()
