from unittest import TestCase

from ..queue_deferral import defer_rows, next_followers


class QueueDeferralOrderTests(TestCase):
    def test_moves_exactly_ten_and_preserves_other_items(self):
        rows = [(i, 3) for i in range(1, 15)]
        followers = next_followers(rows, 2)
        self.assertEqual(followers, list(range(3, 13)))
        self.assertEqual([row[0] for row in defer_rows(rows, [(2, followers)])],
                         [1, *range(3, 13), 2, 13, 14])

    def test_clamps_to_end_of_priority_band(self):
        rows = [(1, 2), (2, 2), (3, 3), (4, 3)]
        self.assertEqual(next_followers(rows, 1), [2])
        self.assertEqual(defer_rows(rows, [(1, [2, 3])]), [(2, 2), (1, 2), (3, 3), (4, 3)])
        self.assertEqual(next_followers(rows, 4), [])

    def test_only_original_followers_and_never_promotes(self):
        rows = [(1, 3), (3, 3), (20, 3)]
        self.assertEqual(defer_rows(rows, [(1, [2, 3])]), [(3, 3), (1, 3), (20, 3)])
        self.assertEqual(defer_rows([(3, 3), (1, 3), (20, 3)], [(1, [2, 3])]),
                         [(3, 3), (1, 3), (20, 3)])
        self.assertEqual(defer_rows([(1, 3), (20, 3)], [(1, [2, 3])]), [(1, 3), (20, 3)])

    def test_priority_change_does_not_move_across_bands(self):
        self.assertEqual(defer_rows([(1, 0), (2, 3)], [(1, [2])]), [(1, 0), (2, 3)])
