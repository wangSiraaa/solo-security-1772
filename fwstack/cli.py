"""命令行入口：analyze / deliver / replay / check / audit，全程离线。"""
from __future__ import annotations

import argparse
import json
import os
import sys

from .analyzer import analyze
from .deliver import build_config, load_config, save_config, verify_fingerprints
from .interpreter import ReplayError, replay
from .lesson import (
    LessonError,
    audit_commission,
    build_bag,
    load_bag_dir,
    load_lesson,
    save_bag,
)
from .model import ISOLATED, SHARED
from .parser import parse_board_file, parse_program_file


def _print_analysis(result) -> None:
    print(f"程序 {result.program.name} 的静态分析结果"
          + (f"（板卡 {result.board.name}）" if result.board else "（未绑定板卡）"))
    print("=" * 72)
    for mr in result.mode_reports.values():
        print(f"[模式 {mr.name}] 入口 {mr.entry}  前台峰值 {mr.fg_peak}B  "
              f"前台执行 {mr.fg_time}us")
        print(f"    最长封闭区间: high {mr.max_closed['high']}us / "
              f"low {mr.max_closed['low']}us")
        print(f"    开放中断点 {len(mr.open_points)} 个:")
        for op in mr.open_points:
            print(f"      - {op.op_id}  开放={','.join(op.mask) or '无'}")
    print("-" * 72)
    for lr in result.level_reports.values():
        verdict = "—" if lr.meets_deadline is None else ("达标" if lr.meets_deadline else "违约")
        print(f"[中断 {lr.level}] handler={lr.handler} 到达上界 {lr.arrivals}/周期")
        print(f"    处理峰值 {lr.handler_peak}B  嵌套峰值 {lr.nested_peak}B  "
              f"处理时间 C={lr.handler_time}us  最长封闭 W={lr.max_closed}us")
        print(f"    最坏延迟 {lr.worst_latency}us  最坏响应 {lr.worst_response}us "
              f"最晚响应 {lr.deadline}us -> {verdict}")
    print("-" * 72)
    period_verdict = ("—" if result.meets_period is None
                      else "满足" if result.meets_period else "超载")
    print(f"每周期最少占用 {result.period_load}us / 采样周期 {result.period}us -> {period_verdict}")
    if result.plans:
        for plan in result.plans.values():
            print(f"[栈接法 {plan.model}] 需 {plan.peak}B，空闲总量 {plan.free_total}B")
            for r in plan.regions:
                where = "放不进" if r.start is None else f"[{r.start},{r.end})"
                print(f"    {r.name}: {r.size}B -> {where}")
            print(f"    结论: {'可装入' if plan.fits else '不可装入'}")
    print("=" * 72)
    if result.gaps:
        print("未获保证的具体缺口：")
        for g in result.gaps:
            print(f"  ✗ {g}")
    else:
        print("所有承诺（峰值/响应/周期/内存）均满足。")


def _split_board_ref(ref: str):
    """板卡引用形式：路径 或 路径:板卡名（仅在路径本身不存在时才按冒号拆分）。"""
    import os
    if not os.path.exists(ref) and ":" in ref:
        path, name = ref.rsplit(":", 1)
        return path, name
    return ref, None


def _cmd_analyze(args) -> int:
    prog = parse_program_file(args.program)
    board = parse_board_file(*_split_board_ref(args.board)) if args.board else None
    result = analyze(prog, board)
    _print_analysis(result)
    return 0 if result.ok else 2


def _cmd_deliver(args) -> int:
    prog = parse_program_file(args.program)
    board = parse_board_file(*_split_board_ref(args.board))
    result = analyze(prog, board)
    if result.gaps and not args.force:
        _print_analysis(result)
        print("\n存在缺口，拒绝交付。修复缺口或显式 --force（仍只能交付放得下的栈接法）。",
              file=sys.stderr)
        return 2
    try:
        cfg = build_config(result, args.stack_model)
    except ValueError as exc:
        print(f"交付失败: {exc}", file=sys.stderr)
        return 2
    save_config(cfg, args.out)
    print(f"已交付配置 {args.out}（栈接法 {args.stack_model}），"
          f"本地解释器可直接 replay；指纹已绑定程序与板卡源文件。")
    if result.gaps:
        print("注意：--force 交付，配置仍受限于已满足的内存/栈项，其余缺口见分析报告。",
              file=sys.stderr)
    return 0


def _cmd_replay(args) -> int:
    cfg = load_config(args.config)
    with open(args.events, "r", encoding="utf-8") as fh:
        event_list = json.load(fh)
    lesson = None
    if args.lesson:
        try:
            lesson = load_lesson(args.lesson)
        except (LessonError, OSError, json.JSONDecodeError) as exc:
            print(f"教案不合法: {exc}", file=sys.stderr)
            return 3
    try:
        result = replay(cfg, event_list, mode=args.mode,
                        base_dir=args.base_dir, lesson=lesson)
    except ReplayError as exc:
        print(f"回放被拒绝: {exc}", file=sys.stderr)
        return 3
    print(f"回放记录（模式 {result.mode}，栈接法 {result.stack_model}）")
    print("-" * 72)
    for rec in result.records:
        print(f"#{rec.seq} {rec.level:4s} 到达={rec.arrival:5d}us "
              f"启动={rec.started if rec.started is not None else '-':>5} "
              f"完成={rec.finished if rec.finished is not None else '-':>5} "
              f"延迟={rec.latency if rec.latency is not None else '-':>5}us "
              f"响应={rec.response if rec.response is not None else '-':>5}us "
              f"[{rec.state}]")
    print(f"实测栈峰值 {result.peak_bytes}B / 配置容量 {result.capacity_bytes}B；"
          f"回放历时 {result.finished_at}us")
    if lesson is not None:
        if result.observations:
            print(f"判定位 {lesson.decision_function}:{lesson.decision_pc}"
                  f"（入口 {lesson.entry}）观测条 {len(result.observations)} 张：")
            for obs in result.observations:
                vals = " ".join(f"{k}={int(v)}" for k, v in obs["values"].items())
                print(f"  {obs['uid']}  事件#{obs['event_seq']}  {vals} "
                      f"-> 实际分支结果 {int(obs['result'])}")
        else:
            print("本次运行没有执行到判定位，不出观测条"
                  "（输入脚本排过但未到该处的中断没有此票）。")
    if result.violations:
        print("回放违约：")
        for v in result.violations:
            print(f"  ✗ {v}")
    else:
        print("回放全部满足交付配置中的保证。")
    if args.bag_out:
        if lesson is None:
            print("装袋需要 --lesson（不设判据的回放不出实录袋）", file=sys.stderr)
            return 3
        bag_id = args.bag_id or os.path.splitext(os.path.basename(args.bag_out))[0]
        scripted = [
            {"event_seq": i, "level": e["level"], "at": e["at"], "input": e["input"]}
            for i, e in enumerate(event_list) if "input" in e
        ]
        bag = build_bag(bag_id, lesson, cfg, result.mode, scripted,
                        result.observations)
        save_bag(bag, args.bag_out)
        print(f"已装袋 {bag_id}（{len(result.observations)} 张观测条，"
              f"封缄 {bag['seal'][:12]}…）-> {args.bag_out}")
    if args.json_out:
        data = {
            "ok": result.ok,
            "peak_bytes": result.peak_bytes,
            "capacity_bytes": result.capacity_bytes,
            "finished_at": result.finished_at,
            "records": [rec.__dict__ for rec in result.records],
            "violations": result.violations,
        }
        if lesson is not None:
            data["observations"] = result.observations
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
    return 0 if result.ok else 2


def _cmd_check(args) -> int:
    cfg = load_config(args.config)
    problems = verify_fingerprints(cfg, base_dir=args.base_dir)
    if problems:
        for p in problems:
            print(f"✗ {p}")
        return 2
    print("✓ 程序与板卡指纹均与交付配置一致，峰值/响应保证仍然有效，可回放。")
    return 0


def _cmd_audit(args) -> int:
    """返检室：验收实录袋，按委托配交接单；凑不齐不拆任何袋。"""
    with open(args.commission, "r", encoding="utf-8") as fh:
        commission = json.load(fh)
    bags = load_bag_dir(args.bag_dir)
    try:
        report = audit_commission(bags, commission)
    except LessonError as exc:
        print(f"委托不合法: {exc}", file=sys.stderr)
        return 3
    print(f"委托课程 {report.lesson}，须出证条件：{'、'.join(report.conditions)}")
    print("-" * 72)
    if report.accepted_bags:
        print(f"验收可用袋（封缄完好、含观测）：{'、'.join(report.accepted_bags)}")
    if report.empty_bags:
        print(f"已到件但无观测（未执行到判定位）：{'、'.join(report.empty_bags)}")
    if report.set_aside:
        print(f"已交给别的柜、本委托不可用：{'、'.join(report.set_aside)}")
    for source, reason in report.rejected:
        print(f"拒收 {source}：{reason}")
    print("-" * 72)
    if report.ok:
        print("交接单（按委托条件次序，字典序第一套不共用袋配对）：")
        for item in report.sheet:
            c = item["condition"]
            o1, o2 = item["observations"]
            held = " ".join(f"{k}={int(v)}" for k, v in item["held"].items())
            print(f"  条件 {c}：交袋 {item['bags'][0]}、{item['bags'][1]} 给该岗拆封")
            print(f"    观察 {o1['uid']}（袋 {o1['bag']}）与 {o2['uid']}（袋 {o2['bag']}）："
                  f"其余条件同（{held or '无'}），{c} "
                  f"{int(item['flipped'][c][0])}->{int(item['flipped'][c][1])}，"
                  f"实际结果 {int(item['results'][0])}->{int(item['results'][1])}")
        rc = 0
    else:
        print("凑不齐整套不共用袋的配对，未拆任何袋：")
        for reason in report.reasons:
            print(f"  ✗ {reason}")
        rc = 2
    if args.sheet_out:
        with open(args.sheet_out, "w", encoding="utf-8") as fh:
            json.dump(report.to_dict(), fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        print(f"配单结果已写入 {args.sheet_out}")
    return rc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fwstack",
        description="完全离线的固件栈检查与装板工具（普通调用/互斥模式/两级标记中断）",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("analyze", help="静态分析程序（可带板卡），报告峰值/响应/内存缺口")
    p.add_argument("program")
    p.add_argument("board", nargs="?")
    p.set_defaults(func=_cmd_analyze)

    p = sub.add_parser("deliver", help="生成可回放的交付配置 JSON")
    p.add_argument("program")
    p.add_argument("board")
    p.add_argument("--stack-model", choices=[SHARED, ISOLATED], required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--force", action="store_true", help="有非内存缺口时仍尝试交付")
    p.set_defaults(func=_cmd_deliver)

    p = sub.add_parser("replay", help="用本地解释器回放短事件列，取回采样记录")
    p.add_argument("config")
    p.add_argument("events")
    p.add_argument("--mode")
    p.add_argument("--base-dir", default=".")
    p.add_argument("--json-out")
    p.add_argument("--lesson", help="教案 JSON：登记判定位、条件名与布尔条件式；"
                                    "只有实际执行到判定位才出观测条")
    p.add_argument("--bag-id", help="实录袋编号（缺省取 --bag-out 文件名主干）")
    p.add_argument("--bag-out", help="把本次运行的观测装袋封缄写到该路径")
    p.set_defaults(func=_cmd_replay)

    p = sub.add_parser("check", help="校验交付配置的源文件指纹是否仍有效")
    p.add_argument("config")
    p.add_argument("--base-dir", default=".")
    p.set_defaults(func=_cmd_check)

    p = sub.add_parser("audit", help="返检室：验收实录袋，按委托配交接单")
    p.add_argument("--bag-dir", required=True, help="返检室收到的实录袋目录")
    p.add_argument("--commission", required=True,
                   help="委托 JSON：须出证的条件名（有序）与已交给别的柜的袋号")
    p.add_argument("--sheet-out", help="把配单结果（交接单或失败原因）写成 JSON")
    p.set_defaults(func=_cmd_audit)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
