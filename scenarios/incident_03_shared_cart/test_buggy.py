import unittest

from buggy import Cart


class TestCart(unittest.TestCase):
    def test_new_cart_starts_empty(self):
        first = Cart()
        first.add("apple")
        self.assertEqual(Cart().items, [])

    def test_carts_are_isolated(self):
        a, b = Cart(), Cart()
        a.add("apple")
        self.assertEqual(b.items, [])

    def test_provided_list_not_mutated(self):
        seed = ["book"]
        cart = Cart(seed)
        cart.add("pen")
        self.assertEqual(seed, ["book"])
        self.assertEqual(cart.items, ["book", "pen"])


if __name__ == "__main__":
    unittest.main()
