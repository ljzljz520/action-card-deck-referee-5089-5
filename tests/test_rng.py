"""有界随机源与 Fisher–Yates 洗牌的回归测试。"""
import unittest

from actiondeck.rng import ScriptedRng, SeededRng, fisher_yates


class TestBoundedRng(unittest.TestCase):
    def test_scripted_values_must_be_in_bounds(self):
        rng = ScriptedRng([0, 1])
        self.assertEqual(rng.next_bounded(2), 0)
        self.assertEqual(rng.next_bounded(3), 1)  # 1 < 3 合法
        with self.assertRaises(RuntimeError):
            rng.next_bounded(2)  # 脚本耗尽

    def test_scripted_out_of_range_rejected(self):
        rng = ScriptedRng([2])
        with self.assertRaises(ValueError):
            rng.next_bounded(2)  # 2 不满足 [0,2)

    def test_seeded_rng_is_deterministic_and_bounded(self):
        a = SeededRng(2026)
        b = SeededRng(2026)
        seq_a = [a.next_bounded(7) for _ in range(20)]
        seq_b = [b.next_bounded(7) for _ in range(20)]
        self.assertEqual(seq_a, seq_b)
        self.assertTrue(all(0 <= v < 7 for v in seq_a))

    def test_fisher_yates_hand_derived_permutation_pick_zero(self):
        # 池 [A, B]，长度 2：i=1 抽 j=0 -> 交换 -> [B, A]
        order, picks = fisher_yates(["A", "B"], ScriptedRng([0]))
        self.assertEqual(order, ["B", "A"])
        self.assertEqual(picks, [{"i": 1, "j": 0}])

    def test_fisher_yates_hand_derived_permutation_pick_self(self):
        # j=1 与自身交换 -> 次序不变
        order, picks = fisher_yates(["A", "B"], ScriptedRng([1]))
        self.assertEqual(order, ["A", "B"])
        self.assertEqual(picks, [{"i": 1, "j": 1}])

    def test_single_card_uses_no_random_source(self):
        rng = ScriptedRng([])
        order, picks = fisher_yates(["X"], rng)
        self.assertEqual(order, ["X"])
        self.assertEqual(picks, [])
        self.assertEqual(rng.calls, 0)


if __name__ == "__main__":
    unittest.main()
