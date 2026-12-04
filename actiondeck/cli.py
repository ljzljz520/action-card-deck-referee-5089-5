"""命令行小演示：在终端打印小牌堆的流转清单与逐牌容器对照。

用法：
    python3 -m actiondeck.cli [scenario] [--seed N] [--strategy phased|whole]
"""
from __future__ import annotations

import argparse

from .compare import execute
from .model import key_label


def print_report(result) -> None:
    print("=" * 78)
    print(f"场景：{result.key}（策略：{result.strategy}，种子：{result.seed}）")
    print("=" * 78)
    print(f"{'次序':>4} {'轮':>2} {'玩家':<4} {'阶段/类型':<16} {'牌实例':<12} 流转")
    print("-" * 78)
    for e in result.ledger.entries:
        card = f"{e.badge or '-'} {e.name or ''}".strip()
        flow = f"{key_label(e.from_key)} → {key_label(e.to_key)}"
        player = e.player or "—"
        phase = f"{e.phase}/{e.kind}"
        print(f"{e.order_in_round:>4} {e.round_no:>2} {player:<4} {phase:<16} {card:<12} {flow}")
        if e.kind in ("reshuffle", "whole-pending-absorb", "tx-merge"):
            print(f"      说明：{e.reason}")
    print("-" * 78)
    print("逐牌容器对照：")
    for row in result.state.container_map():
        print(f"  {row['badge']:<8} {row['name']:<6} 牌面#{row['face']:<2} "
              f"→ {row['container_label']}" + (f"（{row['player']}）" if row["player"] else "")
              + f"  位置#{row['position']}")
    issues = result.state.validate()
    counts = result.state.zone_counts()
    print("-" * 78)
    print(f"各区域张数：{counts}")
    print(f"实例总数：{result.state.total_instances()}；区域合计：{sum(counts.values())}")
    print("不变量：", "通过（各区域合计张数恒定，实例唯一）" if not issues else f"失败 {issues}")
    for note in result.notes:
        print("对照提示：" + note)


def main(argv=None) -> None:
    from .scenarios import SCENARIOS

    parser = argparse.ArgumentParser(description="弃牌触发洗牌的小牌堆命令行演练")
    parser.add_argument("scenario", nargs="?", default="small_reshuffle", choices=sorted(SCENARIOS))
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--strategy", choices=["phased", "whole"], default="phased")
    args = parser.parse_args(argv)
    result = execute(args.scenario, strategy=args.strategy, seed=args.seed)
    print_report(result)


if __name__ == "__main__":
    main()
