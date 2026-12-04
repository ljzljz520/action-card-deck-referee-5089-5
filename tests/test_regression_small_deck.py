"""行动牌堆的核心回归用例。

期望值全部从“弃牌触发洗牌的小牌堆”的给定布局与有界随机脚本手工推导：
- 洗牌采用 Fisher–Yates，i 从末尾向前，j = rng.next_bounded(i+1)；
- 牌库列表末尾为牌顶，抽牌 = pop()；
- 洗回只在牌库为空的抽牌阶段触发，池严格等于当时弃牌堆。

覆盖需求要点：
- 牌库中途耗尽把弃牌洗回，但本次尚未结算的牌不加入（分阶段 vs 整次事务）；
- 两张同名牌分处桌面/弃牌区，洗回后按实例核对，在场牌没有第二份；
- 抽牌途中耗尽牌库，各区域合计张数恒定；
- 弃牌堆缩成一张时逐容器对照；
- 牌库耗尽才洗回、移出游戏区独立；
- 窗口“先弃置再抽牌”的流转清单含玩家与公开时点；
- 只改一处随机输入，两份清单可并排核对。
"""
import unittest

from actiondeck.compare import compare_runs, execute
from actiondeck.engine import DeckExhaustedError, PhasedEngine
from actiondeck.ledger import Ledger
from actiondeck.model import GameState, instantiate_faces
from actiondeck.rng import ScriptedRng
from actiondeck.scenarios import SCENARIOS, build_state, get_scenario


def run_scripted(key, values, steps=None, strategy="phased"):
    return execute(key, strategy=strategy, rng_values=values, steps=steps)


class TestMidDrawExhaustion(unittest.TestCase):
    """另测“抽牌途中耗尽牌库”，预期各区域合计张数恒定为 8。"""

    def test_scripted_expected_flow_and_invariant_after_every_step(self):
        spec = get_scenario("mid_draw")
        state = build_state(spec)
        ledger = Ledger()
        rng = ScriptedRng([0])  # 唯一一次洗牌抽取：i=1, j=0
        engine = PhasedEngine(state, rng, ledger)
        engine.record_setup()

        # 初始恒等不变量
        self.assertEqual(state.validate(), [])
        self.assertEqual(state.total_instances(), 8)
        self.assertEqual(sum(state.zone_counts().values()), 8)

        # 第 1 张：直接消耗牌库唯一的 F03#0
        e1 = engine.draw_one("P1")
        self.assertEqual(e1.iid, "F03#0")
        self.assertEqual(state.draw, [])
        self.assertEqual(state.validate(), [])
        self.assertEqual(sum(state.zone_counts().values()), 8)

        # 第 2 张：牌库耗尽 -> 洗回弃牌 [F07#1, F01#0]，脚本 j=0 交换
        e2 = engine.draw_one("P1")
        reshuffle = [e for e in ledger.entries if e.kind == "reshuffle"][0]
        self.assertEqual(reshuffle.detail["picks"], [{"i": 1, "j": 0}])
        self.assertEqual(reshuffle.detail["result"], ["F01#0", "F07#1"])
        self.assertEqual(reshuffle.detail["included_unsettled"], [])
        # 交换后列表 [F01#0, F07#1]，末尾 F07#1 是牌顶 -> 第 2 张抽到 F07#1
        self.assertEqual(e2.iid, "F07#1")
        self.assertEqual(state.draw, ["F01#0"])
        self.assertEqual(state.discard, [])
        self.assertEqual(state.validate(), [])
        self.assertEqual(sum(state.zone_counts().values()), 8)

        # 第 3 张：抽到洗回后剩下的 F01#0
        e3 = engine.draw_one("P1")
        self.assertEqual(e3.iid, "F01#0")
        self.assertEqual(state.draw, [])
        self.assertEqual(state.validate(), [])
        self.assertEqual(sum(state.zone_counts().values()), 8)

        final = {row["iid"]: row["key"] for row in engine.state.container_map()}
        self.assertEqual(final["F03#0"], "hand:P1")
        self.assertEqual(final["F07#1"], "hand:P1")
        self.assertEqual(final["F01#0"], "hand:P1")
        self.assertEqual(final["F07#0"], "table")   # 桌面同名牌始终未动
        self.assertEqual(final["F09#0"], "exile")  # 移出游戏区独立
        self.assertEqual(final["F05#0"], "hand:P1")
        self.assertEqual(final["F06#0"], "hand:P1")
        self.assertEqual(final["F08#0"], "hand:P2")

        # 台账中动作次序（setup 8 条之后）
        action_iids = [e.iid for e in ledger.entries if e.kind == "move" and e.phase == "抽牌"]
        self.assertEqual(action_iids, ["F03#0", "F07#1", "F01#0"])

    def test_overdraw_stops_at_boundary_but_committed_phases_keep_invariant(self):
        # 连抽 5：3 张成功（含一次途中洗回），第 4 张时牌库与弃堆皆空
        result = run_scripted(
            "mid_draw", [0],
            steps=[{"op": "draw", "player": "P1", "n": 5}],
        )
        self.assertIsNotNone(result.error)
        self.assertIn("DeckExhaustedError", result.error)
        self.assertEqual(result.state.validate(), [])
        self.assertEqual(result.state.total_instances(), 8)
        self.assertEqual(sum(result.state.zone_counts().values()), 8)
        # 已提交的 3 次抽牌都在 P1 手牌：初始 2 + 3 = 5
        self.assertEqual(len(result.state.hands["P1"]), 5)
        self.assertEqual(len([e for e in result.ledger.entries if e.kind == "reshuffle"]), 1)


class TestDuplicateNameInstanceAudit(unittest.TestCase):
    """两张同名牌分处桌面与弃牌区，洗回后按实例核对。"""

    def test_canonical_small_deck_duplicate_pair(self):
        result = run_scripted("small_reshuffle", [0])
        state = result.state
        self.assertIsNone(result.error, result.error)
        self.assertEqual(state.validate(), [])

        cards = state.cards
        self.assertEqual(cards["F07#0"].face, 7)
        self.assertEqual(cards["F07#1"].face, 7)
        self.assertNotEqual(cards["F07#0"].iid, cards["F07#1"].iid)

        loc = result.location_map()
        # 桌面那张同名牌：洗回全程没有被移动，也没有产生第二份
        self.assertEqual(loc["F07#0"], "table")
        table_face7 = [iid for iid in state.table if state.cards[iid].face == 7]
        self.assertEqual(table_face7, ["F07#0"])
        # 弃牌区那张同名牌被洗回并被抽进 P1 手牌（脚本 j=0 时第 4 抽牌顶为 F07#1）
        self.assertEqual(loc["F07#1"], "hand:P1")
        self.assertNotIn("F07#1", state.table)
        self.assertNotIn("F07#1", state.discard)
        # 全场牌面 7 恰好两个实例，分属两个容器
        face7 = [iid for iid in state.cards if state.cards[iid].face == 7]
        self.assertEqual(sorted(face7), ["F07#0", "F07#1"])
        # 总数恒定
        self.assertEqual(sum(state.zone_counts().values()), 8)

        # 完整流转清单里能按实例追踪 F07#1：discard -> draw -> hand:P1
        paths = [(e.iid, e.from_key, e.to_key, e.kind) for e in result.ledger.entries
                  if e.iid == "F07#1"]
        self.assertIn(("F07#1", "discard", "draw", "reshuffle-move"), paths)
        self.assertIn(("F07#1", "draw", "hand:P1", "move"), paths)
        # F07#0 只有初始布置记录，没有任何流转
        f070_events = [e for e in result.ledger.entries if e.iid == "F07#0"]
        self.assertEqual(len(f070_events), 1)
        self.assertEqual(f070_events[0].kind, "setup")


class TestSingleDiscardPile(unittest.TestCase):
    """把弃牌堆缩成一张牌，重洗时对照每张牌所在容器。"""

    def test_single_discard_reshuffle_no_rng_call(self):
        result = run_scripted("single_discard", [])  # 池长 1，不应消耗随机值
        self.assertIsNone(result.error)
        self.assertIsInstance(result.rng, ScriptedRng)
        self.assertEqual(result.rng.calls, 0)
        self.assertEqual(result.state.validate(), [])

        loc = result.location_map()
        self.assertEqual(loc["F07#1"], "hand:P1")  # 唯一弃牌洗回后即被抽走
        self.assertEqual(loc["F07#0"], "table")     # 同名桌面牌不动
        self.assertEqual(loc["F02#0"], "hand:P1")
        self.assertEqual(loc["F09#0"], "exile")
        self.assertEqual(result.state.draw, [])
        self.assertEqual(result.state.discard, [])
        self.assertEqual(sum(result.state.zone_counts().values()), 4)

        # 洗牌汇总轨迹为空 picks、result 即该单牌
        summary = [e for e in result.ledger.entries if e.kind == "reshuffle"][0]
        self.assertEqual(summary.detail["picks"], [])
        self.assertEqual(summary.detail["result"], ["F07#1"])


class TestReshuffleTriggerAndExileIndependence(unittest.TestCase):
    def test_no_reshuffle_while_draw_pile_has_cards(self):
        spec = get_scenario("small_reshuffle")
        state = build_state(spec)
        ledger = Ledger()
        rng = ScriptedRng([])  # 若错误触发洗牌会因脚本耗尽而失败
        engine = PhasedEngine(state, rng, ledger)
        engine.record_setup()
        engine.draw("P1", n=2)  # 牌库初始 3 张，抽 2 张后仍剩 1
        self.assertEqual(rng.calls, 0)
        self.assertEqual([e.kind for e in ledger.entries if e.kind == "reshuffle"], [])
        self.assertEqual(state.discard, ["F07#1", "F01#0"])  # 弃堆原封不动
        self.assertEqual(state.validate(), [])

    def test_exile_never_recycled_when_both_draw_and_discard_empty(self):
        cards, order = instantiate_faces([9, 1])
        st = GameState(cards=cards, original_faces=[9, 1], original_iids=order)
        st.exile = ["F09#0"]
        st.hands["P1"] = ["F01#0"]
        ledger = Ledger()
        engine = PhasedEngine(st, ScriptedRng([]), ledger)
        engine.record_setup()
        with self.assertRaises(DeckExhaustedError):
            engine.draw_one("P1")
        self.assertEqual(st.exile, ["F09#0"])
        self.assertEqual(st.hands["P1"], ["F01#0"])
        self.assertEqual(st.validate(), [])

    def test_exile_card_survives_all_scenarios(self):
        for key in SCENARIOS:
            result = execute(key, seed=1234)
            self.assertEqual(result.state.validate(), [], key)
            exile_cards = result.state.exile
            # 每个场景的移出游戏区牌（F09#0）始终留在 exile
            self.assertIn("F09#0", exile_cards, key)


class TestWindowDiscardThenDraw(unittest.TestCase):
    """从窗口直接将卡放入弃堆再抽牌，并核对清单的玩家与公开时点。"""

    def test_discard_settles_before_reshuffle_pool(self):
        result = run_scripted("window_flow", [0])
        self.assertIsNone(result.error)
        state = result.state
        self.assertEqual(state.validate(), [])
        loc = result.location_map()

        # 先弃置的 F01#0 与原有 F07#1 都已结算进弃堆，洗回后：
        # 脚本 j=0：池 [F07#1,F01#0] -> [F01#0,F07#1]，牌顶 F07#1 被抽走
        self.assertEqual(loc["F01#0"], "draw")
        self.assertEqual(loc["F07#1"], "hand:P1")
        self.assertEqual(loc["F07#0"], "table")
        self.assertEqual(loc["F09#0"], "exile")
        self.assertEqual(loc["F02#0"], "hand:P2")
        self.assertEqual(sum(state.zone_counts().values()), 5)

        entries = result.ledger.entries
        discard_entry = [e for e in entries if e.kind == "move" and e.iid == "F01#0"
                          and e.from_key == "hand:P1"][0]
        self.assertEqual(discard_entry.to_key, "discard")
        self.assertEqual(discard_entry.player, "P1")
        self.assertEqual(discard_entry.visibility, "public")
        self.assertIn("弃置时点", discard_entry.reveal)
        self.assertTrue(discard_entry.detail["settled"])

        # 时序：F01 的弃置条目必须出现在洗回汇总之前
        discard_seq = discard_entry.seq
        reshuffle_seq = [e for e in entries if e.kind == "reshuffle"][0].seq
        self.assertLess(discard_seq, reshuffle_seq)

        # 清单中每条带牌动作都有玩家或明确系统归属，且有公开时点文案
        for e in entries:
            if e.iid is not None:
                self.assertTrue(e.reveal, f"条目 {e.seq} 缺少公开时点")
                self.assertIn(e.visibility, {"public", "private", "secret", "system"})


class TestPhasedVersusWholeTransaction(unittest.TestCase):
    """比较分阶段与整次事务：本次尚未结算的牌不得进入洗回池。"""

    def test_phased_keeps_pending_discard_out(self):
        result = run_scripted("strategy_lab", [0], strategy="phased")
        self.assertIsNone(result.error)
        loc = result.location_map()
        # 分阶段：F05#0 在抽牌洗回之后才于弃置阶段结算 -> 最终在弃牌堆
        self.assertEqual(loc["F05#0"], "discard")
        self.assertEqual(loc["F07#1"], "hand:P1")
        self.assertEqual(loc["F07#0"], "table")
        self.assertEqual(result.state.discard, ["F05#0"])
        self.assertEqual(result.state.validate(), [])
        self.assertFalse([e for e in result.ledger.entries if e.kind == "whole-pending-absorb"])
        summary = [e for e in result.ledger.entries if e.kind == "reshuffle"][0]
        self.assertEqual(summary.detail["included_unsettled"], [])

    def test_whole_transaction_illegally_absorbs_pending_card(self):
        result = run_scripted("strategy_lab", [0], strategy="whole")
        self.assertIsNone(result.error)
        kinds = [(e.kind, e.iid) for e in result.ledger.entries]
        self.assertIn(("whole-pending-absorb", "F05#0"), kinds)
        absorb = [e for e in result.ledger.entries if e.kind == "whole-pending-absorb"][0]
        self.assertTrue(absorb.detail["pending_unsettled"])
        self.assertEqual(absorb.from_key, "hand:P1")
        self.assertEqual(absorb.to_key, "draw")
        # 随后的弃置步骤被合并
        self.assertTrue(any(e.kind == "tx-merge" and e.iid == "F05#0" for e in result.ledger.entries))
        # 整次事务终局与分阶段不同：F05 停在牌库而非弃牌堆
        loc = result.location_map()
        self.assertEqual(loc["F05#0"], "draw")
        self.assertEqual(result.state.validate(), [])  # 即使对照模式越界，实例仍唯一
        self.assertTrue(any("F05#0" in note for note in result.notes))

    def test_compare_runs_strategy_axis_reports_divergence(self):
        # 同一脚本随机源 [0] 下，分阶段 F05 终在弃堆，整次事务 F05 被吸到牌库
        data = compare_runs("strategy_lab", axis="strategy", rng_values=[0])
        changed = [d["iid"] for d in data["location_diff"] if d["changed"]]
        self.assertIn("F05#0", changed)
        self.assertTrue(any(not row["match"] for row in data["alignment"]))
        whole_kinds = [e.kind for e in data["b"].ledger.entries]
        self.assertIn("whole-pending-absorb", whole_kinds)


class TestSingleInputSideBySide(unittest.TestCase):
    """只改小牌堆的一处输入（洗牌的有界取值 0 -> 1），并排核对清单。"""

    def test_only_shuffle_pick_changes_drawn_order(self):
        run_pick0 = run_scripted("mid_draw", [0])
        run_pick1 = run_scripted("mid_draw", [1])

        # 除随机源脚本值外，两份局面初始布局/步骤完全一致
        self.assertEqual(run_pick0.state.original_iids, run_pick1.state.original_iids)
        self.assertEqual(run_pick0.steps, run_pick1.steps)

        draw_iids_0 = [e.iid for e in run_pick0.ledger.entries
                       if e.kind == "move" and e.phase == "抽牌"]
        draw_iids_1 = [e.iid for e in run_pick1.ledger.entries
                       if e.kind == "move" and e.phase == "抽牌"]
        # 期望值（手工推导）：
        # pick=0：第二次抽牌抽到交换到牌顶的 F07#1，第三次 F01#0
        # pick=1：自交换次序不变，第二次抽到原牌顶 F01#0，第三次 F07#1
        self.assertEqual(draw_iids_0, ["F03#0", "F07#1", "F01#0"])
        self.assertEqual(draw_iids_1, ["F03#0", "F01#0", "F07#1"])

        trace0 = [e for e in run_pick0.ledger.entries if e.kind == "reshuffle"][0].detail["picks"]
        trace1 = [e for e in run_pick1.ledger.entries if e.kind == "reshuffle"][0].detail["picks"]
        self.assertEqual(trace0, [{"i": 1, "j": 0}])
        self.assertEqual(trace1, [{"i": 1, "j": 1}])

        data = compare_runs("mid_draw", axis="seed", value_a=101, value_b=202)
        self.assertEqual(data["axis"], "seed")
        self.assertGreater(len(data["alignment"]), 0)
        # 种子 101 的首取有界值为 1，202 为 0 -> 清单顺序出现差异行
        self.assertTrue(any(not row["match"] for row in data["alignment"]))


class TestAllScenariosInvariant(unittest.TestCase):
    def test_every_default_script_preserves_total(self):
        for key, spec in SCENARIOS.items():
            result = execute(key, seed=20260404)
            self.assertIsNone(result.error, f"{key} 脚本不应报错：{result.error}")
            self.assertEqual(result.state.validate(), [], key)
            counts = result.state.zone_counts()
            self.assertEqual(sum(counts.values()), spec.faces.__len__(), key)
            self.assertEqual(result.state.total_instances(), len(spec.faces), key)


if __name__ == "__main__":
    unittest.main()
