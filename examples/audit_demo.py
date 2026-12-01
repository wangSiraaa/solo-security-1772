#!/usr/bin/env python3
"""放行判据审计演示：从登记教案到返检室配单，全程离线、仅用标准库。

幕一：两条件课（X and Y）四次完整实录，四袋都在，配成整套交接单。
幕二：d 那次运行没有到判定口（输入单同样写 11），整套交不齐。
幕三：四次完整实录，但 d 先前已实交给别的工单，同一委托保留。
幕四：换成三条件课程，实际插入练习中断、签本课观测；再把一批实袋
      换到另一个检定柜，重新配单。
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fwstack.analyzer import analyze
from fwstack.deliver import build_config, save_config
from fwstack.interpreter import replay
from fwstack.lesson import (
    COMMISSION_SCHEMA,
    audit_commission,
    build_bag,
    load_lesson,
    save_bag,
)
from fwstack.model import SHARED
from fwstack.parser import parse_board_file, parse_program_file

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROG = os.path.join(ROOT, "examples/programs/sampler.fw")
BOARDS = os.path.join(ROOT, "examples/boards/boards.fwboard")
LESSON_XY = os.path.join(ROOT, "examples/lessons/lesson_xy.json")
LESSON_ABC = os.path.join(ROOT, "examples/lessons/lesson_abc.json")
OUT = os.path.join(ROOT, "build")
os.makedirs(OUT, exist_ok=True)


def hr(title: str) -> None:
    print("\n" + "=" * 76)
    print(title)
    print("=" * 76)


def make_cfg() -> dict:
    prog = parse_program_file(PROG)
    board = parse_board_file(BOARDS, "NANO")
    cfg = build_config(analyze(prog, board), SHARED)
    save_config(cfg, os.path.join(OUT, "nano_sampler_shared.json"))
    return cfg


def run_bag(cfg, lesson, bag_dir, bag_id, events) -> dict:
    """沿现有配置与解释器跑一次教案，把实录装袋封缄。"""
    rep = replay(cfg, events, mode="SAMPLE", base_dir=ROOT, lesson=lesson)
    scripted = [{"event_seq": i, "level": e["level"], "at": e["at"],
                 "input": e["input"]}
                for i, e in enumerate(events) if "input" in e]
    bag = build_bag(bag_id, lesson, cfg, rep.mode, scripted, rep.observations)
    save_bag(bag, os.path.join(bag_dir, f"{bag_id}.json"))
    return bag


def show_run(tag: str, bag: dict) -> None:
    obs = bag["observations"]
    if obs:
        for o in obs:
            vals = " ".join(f"{k}={int(v)}" for k, v in o["values"].items())
            print(f"  袋 {bag['bag_id']}: 观测 {o['uid'][:8]}…  {vals} "
                  f"-> 实际分支结果 {int(o['result'])}")
    else:
        scripts = "、".join(s["input"] for s in bag["scripted_inputs"]) or "无"
        print(f"  袋 {bag['bag_id']}: 输入单写 {scripts}，但未执行到判定位，无观测条")


def show_report(rep) -> None:
    if rep.accepted_bags:
        print(f"  验收可用袋：{'、'.join(rep.accepted_bags)}")
    if rep.empty_bags:
        print(f"  已到件但无观测：{'、'.join(rep.empty_bags)}")
    if rep.set_aside:
        print(f"  已交给别的柜：{'、'.join(rep.set_aside)}")
    for source, reason in rep.rejected:
        print(f"  拒收 {source}：{reason}")
    if rep.ok:
        print("  交接单：")
        for item in rep.sheet:
            c = item["condition"]
            held = " ".join(f"{k}={int(v)}" for k, v in item["held"].items())
            print(f"    条件 {c}：交袋 {'、'.join(item['bags'])} 给该岗拆封"
                  f"（其余条件同：{held or '无'}；{c} 与实际结果都相反）")
            for o in item["observations"]:
                print(f"      指回观察 {o['uid'][:8]}…（袋 {o['bag']}）")
    else:
        print("  凑不齐，未拆任何袋：")
        for reason in rep.reasons:
            print(f"    ✗ {reason}")


def commission(lesson_name, conditions, unavailable=()):
    return {"schema": COMMISSION_SCHEMA, "lesson": lesson_name,
            "conditions": conditions, "unavailable_bags": list(unavailable)}


def act_one(cfg, lesson) -> None:
    hr("幕一：许可式 X and Y，a/d 独立跑出 11、b 为 01、c 为 10，四袋都在")
    bag_dir = os.path.join(OUT, "bags_xy")
    runs = [
        ("a", [{"at": 1000, "level": "high", "input": "11"}]),
        ("b", [{"at": 1000, "level": "high", "input": "01"}]),
        ("c", [{"at": 1000, "level": "high", "input": "10"}]),
        ("d", [{"at": 1200, "level": "high", "input": "11"}]),
    ]
    bags = [(f"{i}.json", run_bag(cfg, lesson, bag_dir, i, ev)) for i, ev in runs]
    for _, bag in bags:
        show_run("run", bag)
    print("\n返检室配单（委托：出证 X、Y）：")
    show_report(audit_commission(bags, commission("lesson-xy", ["X", "Y"])))


def act_two(cfg, lesson) -> None:
    hr("幕二：d 那次运行没有到判定口（低级中断，输入单同样写 11）")
    bag_dir = os.path.join(OUT, "bags_xy_missing")
    runs = [
        ("a", [{"at": 1000, "level": "high", "input": "11"}]),
        ("b", [{"at": 1000, "level": "high", "input": "01"}]),
        ("c", [{"at": 1000, "level": "high", "input": "10"}]),
        ("d", [{"at": 1000, "level": "low", "input": "11"}]),   # 到不了判定口
    ]
    bags = [(f"{i}.json", run_bag(cfg, lesson, bag_dir, i, ev)) for i, ev in runs]
    for _, bag in bags:
        show_run("run", bag)
    print("\nX、Y 分别想找都还有一对，整套却交不齐：")
    show_report(audit_commission(bags, commission("lesson-xy", ["X", "Y"])))


def act_three(cfg, lesson) -> None:
    hr("幕三：四次完整实录，但袋 d 先前已实交给别的工单")
    bag_dir = os.path.join(OUT, "bags_xy")
    bags = []
    for fname in sorted(os.listdir(bag_dir)):
        with open(os.path.join(bag_dir, fname), encoding="utf-8") as fh:
            bags.append((fname, json.load(fh)))
    print("  四袋实录都在返检室收到，但委托注明 d 已交给别的柜。")
    show_report(audit_commission(
        bags, commission("lesson-xy", ["X", "Y"], unavailable=["d"])))


def act_four(cfg) -> None:
    hr("幕四：三条件课程 (A and B) or C，实际插入练习中断、签本课观测")
    lesson = load_lesson(LESSON_ABC)
    bag_dir = os.path.join(OUT, "bags_abc")
    # p/u 是两次独立跑出的 110；练习中断实际插入（高级事件携带输入脚本）
    runs = [("p", "110", 1000), ("q", "010", 1000), ("r", "100", 1000),
            ("s", "000", 1000), ("t", "001", 1000), ("u", "110", 1200)]
    bags = []
    for bag_id, bits, at in runs:
        bag = run_bag(cfg, lesson, bag_dir, bag_id,
                      [{"at": at, "level": "high", "input": bits}])
        bags.append((f"{bag_id}.json", bag))
        show_run("run", bag)
    print("\n六袋都在时配单：")
    show_report(audit_commission(bags, commission("lesson-abc", ["A", "B", "C"])))
    print("\n换一批实袋到另一个检定柜（u 不可用于本委托），重新配单：")
    show_report(audit_commission(
        bags, commission("lesson-abc", ["A", "B", "C"], unavailable=["u"])))


if __name__ == "__main__":
    cfg = make_cfg()
    lesson_xy = load_lesson(LESSON_XY)
    act_one(cfg, lesson_xy)
    act_two(cfg, lesson_xy)
    act_three(cfg, lesson_xy)
    act_four(cfg)
    hr("演示结束")
