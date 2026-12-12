import unittest

from buggy import paginate


class TestPaginate(unittest.TestCase):
    def test_first_page_full(self):
        self.assertEqual(paginate(list(range(1, 11)), 1, 3), [1, 2, 3])

    def test_second_page_full(self):
        self.assertEqual(paginate(list(range(1, 11)), 2, 3), [4, 5, 6])

    def test_last_partial_page(self):
        self.assertEqual(paginate(list(range(1, 11)), 4, 3), [10])

    def test_exact_fit(self):
        self.assertEqual(paginate([1, 2, 3, 4], 2, 2), [3, 4])


if __name__ == "__main__":
    unittest.main()
