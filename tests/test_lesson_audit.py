"""放行判据审计的单元测试：教案观测、实录袋验收、返检室配单。

对应教案示例：许可式 X and Y 的四袋实录（a/d 是两次独立跑出的 11，
b 为 01，c 为 10），以及三条件课程 (A and B) or C。
运行：python3 -m unittest discover -s tests
"""
import json
import os
import shutil
import tempfile
import unittest

from fwstack.analyzer import analyze
from fwstack.cli import main as cli_main
from fwstack.deliver import build_config, load_config
from fwstack.interpreter import ReplayError, replay
from fwstack.lesson import (
    COMMISSION_SCHEMA,
    LessonError,
    audit_commission,
    build_bag,
    find_controls,
    load_lesson,
    parse_lesson,
    verify_bag,
    Obs,
)
from fwstack.model import SHARED
from fwstack.parser import parse_board_file, parse_program_file

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROG = os.path.join(ROOT, "examples/programs/sampler.fw")
BOARDS = os.path.join(ROOT, "examples/boards/boards.fwboard")
LESSON_XY = os.path.join(ROOT, "examples/lessons/lesson_xy.json")
LESSON_ABC = os.path.join(ROOT, "examples/lessons/lesson_abc.json")
OLD_CFG = os.path.join(ROOT, "build/nano_sampler_shared.json")


def _cfg():
    prog = parse_program_file(PROG)
    board = parse_board_file(BOARDS, "NANO")
    return build_config(analyze(prog, board), SHARED)


def _commission(conditions, **extra):
    com = {"schema": COMMISSION_SCHEMA, "lesson": "lesson-xy",
           "conditions": conditions}
    com.update(extra)
    return com


class LessonTests(unittest.TestCase):
    def test_expression_forms(self):
        lesson = parse_lesson({
            "schema": "fwstack/lesson/v1", "name": "t", "entry": "e",
            "decision": {"function": "f", "pc": 0},
            "conditions": ["X", "Y", "Z"],
            "expression": "(X and not Y) or Z",
        })
        self.assertTrue(lesson.evaluate({"X": True, "Y": False, "Z": False}))
        self.assertFalse(lesson.evaluate({"X": True, "Y": True, "Z": False}))
        self.assertTrue(lesson.evaluate({"X": False, "Y": True, "Z": True}))

    def test_expression_rejects_unknown_condition(self):
        with self.assertRaises(LessonError):
            parse_lesson({
                "schema": "fwstack/lesson/v1", "name": "t", "entry": "e",
                "decision": {"function": "f", "pc": 0},
                "conditions": ["X"], "expression": "X and W",
            })

    def test_input_whitelist(self):
        lesson = load_lesson(LESSON_XY)
        self.assertEqual(lesson.parse_input("10"), {"X": True, "Y": False})
        with self.assertRaises(LessonError):
            lesson.parse_input("1")            # 位宽不符
        with self.assertRaises(LessonError):
            lesson.parse_input("2")

    def test_replay_rejects_bad_decision_site(self):
        bad = parse_lesson({
            "schema": "fwstack/lesson/v1", "name": "t", "entry": "hi_isr",
            "decision": {"function": "hi_capture", "pc": 5},
            "conditions": ["X"], "expression": "X",
        })
        with self.assertRaises(ReplayError):
            replay(_cfg(), [{"at": 100, "level": "high", "input": "1"}],
                   mode="SAMPLE", base_dir=ROOT, lesson=bad)


class ObservationTests(unittest.TestCase):
    """只有实际执行到判定位才出观测条；旧课回放照办。"""

    def setUp(self):
        self.cfg = _cfg()
        self.lesson = load_lesson(LESSON_XY)

    def test_observation_only_when_gate_reached(self):
        # 高级中断实际执行到判定位：出观测条，写明配置位置外的全部要素
        rep = replay(self.cfg, [{"at": 1000, "level": "high", "input": "11"}],
                     mode="SAMPLE", base_dir=ROOT, lesson=self.lesson)
        self.assertEqual(len(rep.observations), 1)
        obs = rep.observations[0]
        self.assertEqual(obs["location"],
                         {"entry": "hi_isr", "function": "hi_capture", "pc": 0})
        self.assertEqual(obs["values"], {"X": True, "Y": True})
        self.assertIs(obs["result"], True)
        # 低级中断被完整服务，但判定位在高级处理函数内：没有此票
        rep2 = replay(self.cfg, [{"at": 1000, "level": "low", "input": "11"}],
                      mode="SAMPLE", base_dir=ROOT, lesson=self.lesson)
        self.assertEqual(rep2.records[0].state, "served")
        self.assertEqual(rep2.observations, [])

    def test_queued_script_without_service_gets_no_ticket(self):
        # 输入脚本随事件排过，但回放因超承诺被拒绝：一张票都不出
        with self.assertRaises(ReplayError):
            replay(self.cfg,
                   [{"at": i * 100, "level": "high", "input": "11"}
                    for i in range(3)],
                   mode="SAMPLE", base_dir=ROOT, lesson=self.lesson)

    def test_nested_interrupt_observes_own_script(self):
        # 低级在办、高级插入：高级处理到判定位时用的是高级事件的脚本
        events = [{"at": 1000, "level": "low", "input": "01"},
                  {"at": 1500, "level": "high", "input": "10"}]
        rep = replay(self.cfg, events, mode="SAMPLE", base_dir=ROOT,
                     lesson=self.lesson)
        self.assertEqual(len(rep.observations), 1)
        self.assertEqual(rep.observations[0]["event_seq"], 1)
        self.assertEqual(rep.observations[0]["values"], {"X": True, "Y": False})
        self.assertIs(rep.observations[0]["result"], False)

    def test_old_replay_unchanged_without_lesson(self):
        # 不设判据的旧课回放：行为与观测条数量均照旧
        events = [{"at": 1000, "level": "low"}, {"at": 1500, "level": "high"}]
        rep = replay(self.cfg, events, mode="SAMPLE", base_dir=ROOT)
        self.assertTrue(rep.ok, rep.violations)
        self.assertEqual(rep.observations, [])
        # 既有交付配置（build/ 里的旧配置）照办
        old = load_config(OLD_CFG)
        rep2 = replay(old, events, mode="SAMPLE", base_dir=ROOT)
        self.assertTrue(rep2.ok, rep2.violations)
        self.assertEqual(rep2.observations, [])


class BagTests(unittest.TestCase):
    def setUp(self):
        self.cfg = _cfg()
        self.lesson = load_lesson(LESSON_XY)

    def _run_bag(self, bag_id, events):
        rep = replay(self.cfg, events, mode="SAMPLE", base_dir=ROOT,
                     lesson=self.lesson)
        scripted = [{"event_seq": i, "level": e["level"], "at": e["at"],
                     "input": e["input"]}
                    for i, e in enumerate(events) if "input" in e]
        return build_bag(bag_id, self.lesson, self.cfg, rep.mode,
                         scripted, rep.observations)

    def test_seal_detects_tampering(self):
        bag = self._run_bag("a", [{"at": 1000, "level": "high", "input": "11"}])
        self.assertEqual(verify_bag(bag), [])
        tampered = dict(bag)
        tampered["observations"] = []          # 拆封后改动内容
        self.assertTrue(verify_bag(tampered))

    def test_independent_runs_are_distinct_bags(self):
        # a、d 是两次独立跑出的 11：内容同值，但观察 uid 不同，是两袋
        a = self._run_bag("a", [{"at": 1000, "level": "high", "input": "11"}])
        d = self._run_bag("d", [{"at": 1000, "level": "high", "input": "11"}])
        self.assertNotEqual(a["observations"][0]["uid"],
                            d["observations"][0]["uid"])
        self.assertNotEqual(a["seal"], d["seal"])

    def test_electronic_copy_is_not_new_evidence(self):
        bag = self._run_bag("a", [{"at": 1000, "level": "high", "input": "11"}])
        copy = json.loads(json.dumps(bag))     # 同一观察的第二份电子拷贝
        bags = [("a.json", bag), ("a_copy.json", copy)]
        rep = audit_commission(bags, _commission(["X"]))
        self.assertEqual(rep.accepted_bags, ["a"])
        self.assertTrue(any("电子拷贝" in r for _, r in rep.rejected))


class AuditXYTests(unittest.TestCase):
    """例：许可式 X and Y；a/d 独立跑出 11，b 为 01，c 为 10。"""

    def setUp(self):
        self.cfg = _cfg()
        self.lesson = load_lesson(LESSON_XY)

    def _run_bag(self, bag_id, events):
        rep = replay(self.cfg, events, mode="SAMPLE", base_dir=ROOT,
                     lesson=self.lesson)
        scripted = [{"event_seq": i, "level": e["level"], "at": e["at"],
                     "input": e["input"]}
                    for i, e in enumerate(events) if "input" in e]
        return (f"{bag_id}.json",
                build_bag(bag_id, self.lesson, self.cfg, rep.mode,
                          scripted, rep.observations))

    def _four_bags(self):
        return [
            self._run_bag("a", [{"at": 1000, "level": "high", "input": "11"}]),
            self._run_bag("b", [{"at": 1000, "level": "high", "input": "01"}]),
            self._run_bag("c", [{"at": 1000, "level": "high", "input": "10"}]),
            self._run_bag("d", [{"at": 1200, "level": "high", "input": "11"}]),
        ]

    def test_all_four_bags_open_the_review(self):
        rep = audit_commission(self._four_bags(), _commission(["X", "Y"]))
        self.assertTrue(rep.ok, rep.reasons)
        sheet = {item["condition"]: item["bags"] for item in rep.sheet}
        self.assertEqual(sheet, {"X": ["a", "b"], "Y": ["c", "d"]})
        # 交接单指回两次真正的观察
        for item in rep.sheet:
            self.assertEqual(len(item["observations"]), 2)
            self.assertEqual({o["bag"] for o in item["observations"]},
                             set(item["bags"]))
            self.assertNotEqual(item["results"][0], item["results"][1])

    def test_lexicographically_first_set(self):
        # X 另有 (b,d)、Y 另有 (a,c) 可选；字典序第一套是 ((a,b),(c,d))
        rep = audit_commission(self._four_bags(), _commission(["X", "Y"]))
        seq = [tuple(item["bags"]) for item in rep.sheet]
        self.assertEqual(seq, [("a", "b"), ("c", "d")])

    def test_run_d_missing_gate_blocks_the_set(self):
        # d 那次运行没有到判定口（低级中断，输入单同样写 11）：
        # X、Y 分别想找都还有一对，整套却交不齐
        bags = self._four_bags()
        bags[3] = self._run_bag("d", [{"at": 1000, "level": "low", "input": "11"}])
        rep = audit_commission(bags, _commission(["X", "Y"]))
        self.assertFalse(rep.ok)
        self.assertEqual(rep.empty_bags, ["d"])
        self.assertEqual(rep.individual, {"X": [("a", "b")], "Y": [("a", "c")]})
        self.assertTrue(any("必经袋 a" in r for r in rep.reasons))
        self.assertTrue(any("未拆任何袋" in r for r in rep.reasons))
        self.assertEqual(rep.sheet, [])        # 凑不齐就不拆任何袋

    def test_bag_d_handed_to_another_cabinet(self):
        # 四次完整实录，但 d 先前已实交给别的工单：同一委托保留
        com = _commission(["X", "Y"], unavailable_bags=["d"])
        rep = audit_commission(self._four_bags(), com)
        self.assertFalse(rep.ok)
        self.assertEqual(rep.set_aside, ["d"])
        self.assertEqual(rep.individual, {"X": [("a", "b")], "Y": [("a", "c")]})
        self.assertTrue(any("委托保留" in r for r in rep.reasons))

    def test_two_flipped_bits_do_not_count_as_control(self):
        # 11 成功、00 失败同时改了两项，不能充对照
        bags = [
            self._run_bag("a", [{"at": 1000, "level": "high", "input": "11"}]),
            self._run_bag("e", [{"at": 1000, "level": "high", "input": "00"}]),
        ]
        rep = audit_commission(bags, _commission(["X"]))
        self.assertFalse(rep.ok)
        self.assertEqual(rep.individual, {"X": []})

    def test_one_bag_cannot_serve_two_posts(self):
        # 一次运行两个高级事件（11 与 01）同装一袋：出证要交两袋原件
        bag = self._run_bag("a", [
            {"at": 1000, "level": "high", "input": "11"},
            {"at": 1500, "level": "high", "input": "01"},
        ])
        self.assertEqual(len(bag[1]["observations"]), 2)
        rep = audit_commission([bag], _commission(["X"]))
        self.assertFalse(rep.ok)
        self.assertEqual(rep.individual, {"X": []})


class AuditABCTests(unittest.TestCase):
    """三条件课程 (A and B) or C：实际插入练习中断、签观测、移柜重配。"""

    def setUp(self):
        self.cfg = _cfg()
        self.lesson = load_lesson(LESSON_ABC)

    def _run_bag(self, bag_id, bits, at=1000):
        rep = replay(self.cfg, [{"at": at, "level": "high", "input": bits}],
                     mode="SAMPLE", base_dir=ROOT, lesson=self.lesson)
        scripted = [{"event_seq": 0, "level": "high", "at": at, "input": bits}]
        return (f"{bag_id}.json",
                build_bag(bag_id, self.lesson, self.cfg, rep.mode,
                          scripted, rep.observations))

    def _six_bags(self):
        # p/u 是两次独立跑出的 110；q=010 r=100 s=000 t=001
        return [self._run_bag("p", "110"), self._run_bag("q", "010"),
                self._run_bag("r", "100"), self._run_bag("s", "000"),
                self._run_bag("t", "001"), self._run_bag("u", "110", at=1200)]

    def _commission(self, **extra):
        com = {"schema": COMMISSION_SCHEMA, "lesson": "lesson-abc",
               "conditions": ["A", "B", "C"]}
        com.update(extra)
        return com

    def test_three_condition_full_set(self):
        rep = audit_commission(self._six_bags(), self._commission())
        self.assertTrue(rep.ok, rep.reasons)
        sheet = {item["condition"]: item["bags"] for item in rep.sheet}
        # A:(010,110) B:(100,110) C:(000,001)，110 的两袋各付一岗
        self.assertEqual(sheet, {"A": ["p", "q"], "B": ["r", "u"], "C": ["s", "t"]})
        used = [b for item in rep.sheet for b in item["bags"]]
        self.assertEqual(len(used), len(set(used)))     # 不共用袋

    def test_moving_bags_to_another_cabinet_blocks_the_set(self):
        # 换一批实袋到另一个检定柜（u 不可用于本委托）后重新配单：
        # A、B 各自仍有一对，但都要动用袋 p
        com = self._commission(unavailable_bags=["u"])
        rep = audit_commission(self._six_bags(), com)
        self.assertFalse(rep.ok)
        self.assertEqual(rep.set_aside, ["u"])
        self.assertEqual(rep.individual["A"], [("p", "q")])
        self.assertEqual(rep.individual["B"], [("p", "r")])
        self.assertEqual(rep.individual["C"], [("s", "t")])
        self.assertTrue(any("必经袋 p" in r for r in rep.reasons))


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.cfg_path = os.path.join(self.tmp, "cfg.json")
        from fwstack.deliver import save_config
        save_config(_cfg(), self.cfg_path)

    def _events(self, *specs):
        path = os.path.join(self.tmp, f"events_{len(specs)}_{abs(hash(specs))}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump([{"at": at, "level": lvl, "input": bits}
                       for at, lvl, bits in specs], fh)
        return path

    def test_replay_lesson_writes_sealed_bag_then_audit(self):
        bag_dir = os.path.join(self.tmp, "bags")
        for bag_id, bits in [("a", "11"), ("b", "01"), ("c", "10"), ("d", "11")]:
            rc = cli_main([
                "replay", self.cfg_path, self._events((1000, "high", bits)),
                "--mode", "SAMPLE", "--base-dir", ROOT,
                "--lesson", LESSON_XY, "--bag-id", bag_id,
                "--bag-out", os.path.join(bag_dir, f"{bag_id}.json"),
            ])
            self.assertEqual(rc, 0)
        com_path = os.path.join(self.tmp, "commission.json")
        with open(com_path, "w", encoding="utf-8") as fh:
            json.dump(_commission(["X", "Y"]), fh)
        sheet_path = os.path.join(self.tmp, "sheet.json")
        rc = cli_main(["audit", "--bag-dir", bag_dir,
                       "--commission", com_path, "--sheet-out", sheet_path])
        self.assertEqual(rc, 0)
        with open(sheet_path, encoding="utf-8") as fh:
            sheet = json.load(fh)
        self.assertTrue(sheet["ok"])
        got = {item["condition"]: item["bags"] for item in sheet["sheet"]}
        self.assertEqual(got, {"X": ["a", "b"], "Y": ["c", "d"]})

    def test_replay_without_lesson_keeps_old_behavior(self):
        path = os.path.join(self.tmp, "events_plain.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump([{"at": 1000, "level": "low"}], fh)
        rc = cli_main(["replay", self.cfg_path, path,
                       "--mode", "SAMPLE", "--base-dir", ROOT])
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
