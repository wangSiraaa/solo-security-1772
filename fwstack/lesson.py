"""放行判据审计：教案登记、观测实录袋、返检室配单（仅标准库）。

教案（lesson）是一份独立 JSON，登记某一处理入口上的判定位、条件名、
布尔条件式与允许的测试输入；它不改动程序源文件，因此既有交付配置的
指纹不受影响，不设判据的装板与旧课回放照办。

解释器只在实际执行到判定位时出观测条；输入脚本随中断事件提交，
脚本排过但没执行到该处的中断没有此票。每次运行留下一袋编号实录，
袋内含封缄（sha256）；返检室只验收确实收到且封缄完好的袋，同一观察
的电子拷贝不算新物证。

配单规则：为某个条件出证需要同位置、同配置、其余条件全同、该位与
实际结果都相反的两次观察（分属两袋）；一袋只能付给一个岗一次。整套
委托取不共用袋、按委托条件次序字典序第一的配对；凑不齐就不拆任何袋，
交待各条件单独的对照与不能同时交的原因，委托保留。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field

LESSON_SCHEMA = "fwstack/lesson/v1"
BAG_SCHEMA = "fwstack/bag/v1"
COMMISSION_SCHEMA = "fwstack/commission/v1"


class LessonError(Exception):
    """教案、实录袋或委托不合法。"""


# ---------------------------------------------------------------------------
# 布尔条件式：and / or / not / 括号，操作数为登记的条件名
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"\s*(and|or|not|\(|\)|[A-Za-z_][A-Za-z0-9_]*)")


def _tokenize_expr(text: str) -> list[str]:
    tokens: list[str] = []
    pos = 0
    while pos < len(text):
        m = _TOKEN_RE.match(text, pos)
        if not m:
            raise LessonError(f"条件式 {text!r} 第 {pos + 1} 个字符附近无法解析")
        tokens.append(m.group(1))
        pos = m.end()
    if not tokens:
        raise LessonError("条件式为空")
    return tokens


class _ExprParser:
    def __init__(self, text: str, conditions: tuple[str, ...]):
        self.tokens = _tokenize_expr(text)
        self.pos = 0
        self.conditions = set(conditions)

    def parse(self):
        node = self._or()
        if self.pos != len(self.tokens):
            raise LessonError(f"条件式在 {self.tokens[self.pos]!r} 处有多余内容")
        return node

    def _or(self):
        node = self._and()
        while self.pos < len(self.tokens) and self.tokens[self.pos] == "or":
            self.pos += 1
            node = ("or", node, self._and())
        return node

    def _and(self):
        node = self._not()
        while self.pos < len(self.tokens) and self.tokens[self.pos] == "and":
            self.pos += 1
            node = ("and", node, self._not())
        return node

    def _not(self):
        if self.pos < len(self.tokens) and self.tokens[self.pos] == "not":
            self.pos += 1
            return ("not", self._not())
        return self._atom()

    def _atom(self):
        if self.pos >= len(self.tokens):
            raise LessonError("条件式意外结束")
        tok = self.tokens[self.pos]
        self.pos += 1
        if tok == "(":
            node = self._or()
            if self.pos >= len(self.tokens) or self.tokens[self.pos] != ")":
                raise LessonError("条件式括号不配对")
            self.pos += 1
            return node
        if tok in ("and", "or", "not", ")"):
            raise LessonError(f"条件式在 {tok!r} 处缺少条件名")
        if tok not in self.conditions:
            raise LessonError(f"条件式引用了未登记的条件 {tok!r}")
        return ("var", tok)


def evaluate_expr(node, values: dict[str, bool]) -> bool:
    kind = node[0]
    if kind == "var":
        return bool(values[node[1]])
    if kind == "not":
        return not evaluate_expr(node[1], values)
    if kind == "and":
        return evaluate_expr(node[1], values) and evaluate_expr(node[2], values)
    return evaluate_expr(node[1], values) or evaluate_expr(node[2], values)


# ---------------------------------------------------------------------------
# 教案
# ---------------------------------------------------------------------------

def _canonical(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@dataclass
class Lesson:
    """登记在某一处理入口上的放行判据。"""
    name: str
    entry: str                       # 处理入口（函数名，通常是中断处理函数）
    decision_function: str           # 判定位：函数名 + 语句序号
    decision_pc: int
    conditions: tuple[str, ...]      # 条件名，顺序即输入位序
    expression: str                  # 布尔条件式（放行判据）
    inputs: tuple[str, ...] | None   # 登记的测试输入白名单，None=不限制
    fingerprint: str = ""
    _expr: object = None

    def location(self) -> dict:
        return {"entry": self.entry, "function": self.decision_function,
                "pc": self.decision_pc}

    def evaluate(self, values: dict[str, bool]) -> bool:
        return evaluate_expr(self._expr, values)

    def parse_input(self, raw) -> dict[str, bool]:
        """把事件携带的输入脚本（位串或对象）规范成条件取值表。"""
        if isinstance(raw, str):
            if len(raw) != len(self.conditions) or any(ch not in "01" for ch in raw):
                raise LessonError(
                    f"输入脚本 {raw!r} 应为 {len(self.conditions)} 位 0/1 串"
                    f"（条件序 {'、'.join(self.conditions)}）"
                )
            values = {name: ch == "1" for name, ch in zip(self.conditions, raw)}
            if self.inputs is not None and raw not in self.inputs:
                raise LessonError(f"输入脚本 {raw!r} 不在本课登记的测试输入内")
            return values
        if isinstance(raw, dict):
            unknown = set(raw) - set(self.conditions)
            missing = set(self.conditions) - set(raw)
            if unknown or missing:
                raise LessonError(
                    f"输入脚本的条件名与教案不符（多余 {sorted(unknown)}，缺少 {sorted(missing)}）"
                )
            return {name: bool(raw[name]) for name in self.conditions}
        raise LessonError(f"输入脚本 {raw!r} 应为 0/1 位串或条件名取值对象")


def parse_lesson(data: dict) -> Lesson:
    if data.get("schema") != LESSON_SCHEMA:
        raise LessonError(f"教案格式应为 {LESSON_SCHEMA!r}，实际 {data.get('schema')!r}")
    try:
        name = data["name"]
        entry = data["entry"]
        decision = data["decision"]
        conditions = tuple(data["conditions"])
        expression = data["expression"]
    except KeyError as exc:
        raise LessonError(f"教案缺少字段 {exc}") from None
    if not conditions or len(set(conditions)) != len(conditions):
        raise LessonError("教案的条件名列表为空或有重复")
    decision_function = decision.get("function")
    decision_pc = decision.get("pc")
    if not isinstance(decision_function, str) or not isinstance(decision_pc, int) \
            or decision_pc < 0:
        raise LessonError("判定位应为 {\"function\": 函数名, \"pc\": 非负语句序号}")
    inputs = data.get("inputs")
    if inputs is not None:
        inputs = tuple(inputs)
        for raw in inputs:
            if not isinstance(raw, str) or len(raw) != len(conditions) \
                    or any(ch not in "01" for ch in raw):
                raise LessonError(f"登记的测试输入 {raw!r} 应为 {len(conditions)} 位 0/1 串")
    lesson = Lesson(name, entry, decision_function, decision_pc,
                    conditions, expression, inputs)
    lesson._expr = _ExprParser(expression, conditions).parse()
    lesson.fingerprint = hashlib.sha256(
        _canonical({
            "name": name, "entry": entry,
            "decision": {"function": decision_function, "pc": decision_pc},
            "conditions": list(conditions), "expression": expression,
            "inputs": list(inputs) if inputs is not None else None,
        }).encode("utf-8")
    ).hexdigest()[:16]
    return lesson


def load_lesson(path: str) -> Lesson:
    with open(path, "r", encoding="utf-8") as fh:
        return parse_lesson(json.load(fh))


def validate_lesson_against_program(lesson: Lesson, prog) -> list[str]:
    """对照程序检查教案可执行性，返回问题列表（空=可执行）。"""
    problems: list[str] = []
    fn = prog.functions.get(lesson.entry)
    if fn is None:
        problems.append(f"处理入口 {lesson.entry!r} 在程序 {prog.name} 中未定义")
    dfn = prog.functions.get(lesson.decision_function)
    if dfn is None:
        problems.append(f"判定位函数 {lesson.decision_function!r} 在程序 {prog.name} 中未定义")
    else:
        n = len(dfn.body)          # 语句序号 len(body) 指函数体末尾的隐式 work
        if lesson.decision_pc > n or (lesson.decision_pc == n and not dfn.work):
            problems.append(
                f"判定位 {lesson.decision_function}:{lesson.decision_pc} 不存在"
                f"（该函数共 {n} 条语句" + ("，末尾无 work 语句）" if not dfn.work else "）")
            )
    return problems


# ---------------------------------------------------------------------------
# 实录袋：每次运行一袋，编号、封缄；电子拷贝与破封袋在验收时被拒
# ---------------------------------------------------------------------------

def config_identity(cfg: dict, mode: str) -> dict:
    """观测所属的那次配置：程序/板卡指纹、栈接法、运行模式。"""
    return {
        "program_fingerprint": cfg["program"]["fingerprint"],
        "board_fingerprint": cfg["board"]["fingerprint"],
        "stack_model": cfg["stack_model"],
        "mode": mode,
    }


def build_bag(bag_id: str, lesson: Lesson, cfg: dict, mode: str,
              scripted: list[dict], observations: list[dict]) -> dict:
    """把一次运行的脚本与观测装袋封缄。observations 来自解释器。"""
    payload = {
        "schema": BAG_SCHEMA,
        "bag_id": bag_id,
        "lesson": {"name": lesson.name, "fingerprint": lesson.fingerprint},
        "config": config_identity(cfg, mode),
        "scripted_inputs": scripted,      # 本次排过的输入脚本（未必都到了判定位）
        "observations": observations,     # 实际执行到判定位才有的观测条
    }
    payload["seal"] = hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()
    return payload


def verify_bag(bag: dict) -> list[str]:
    """验收一袋实录，返回问题列表（空=封缄完好）。"""
    if bag.get("schema") != BAG_SCHEMA:
        return [f"袋格式应为 {BAG_SCHEMA!r}，实际 {bag.get('schema')!r}"]
    seal = bag.get("seal")
    if not isinstance(seal, str):
        return ["袋上没有封缄"]
    payload = {k: v for k, v in bag.items() if k != "seal"}
    actual = hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()
    if actual != seal:
        return ["封缄破损：袋内实录与封缄不符，按未收到处理"]
    return []


def save_bag(bag: dict, path: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(bag, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def load_bag_dir(bag_dir: str) -> list[tuple[str, dict]]:
    """按文件名序读出返检室收到的全部袋（来源名, 袋）。"""
    out: list[tuple[str, dict]] = []
    for fname in sorted(os.listdir(bag_dir)):
        if not fname.endswith(".json"):
            continue
        path = os.path.join(bag_dir, fname)
        with open(path, "r", encoding="utf-8") as fh:
            out.append((fname, json.load(fh)))
    return out


# ---------------------------------------------------------------------------
# 返检室配单
# ---------------------------------------------------------------------------

@dataclass
class Obs:
    """一条可用观测：袋号、观察 uid、位置、配置、各条件取值与实际结果。"""
    bag_id: str
    uid: str
    location_key: tuple
    config_key: tuple
    values: dict[str, bool]
    result: bool


@dataclass
class Pair:
    """某个条件的一对对照：分属两袋、其余条件全同、该位与结果都相反。"""
    condition: str
    first: Obs
    second: Obs

    @property
    def bags(self) -> tuple[str, str]:
        return tuple(sorted((self.first.bag_id, self.second.bag_id)))


@dataclass
class AuditReport:
    ok: bool
    lesson: str
    conditions: list[str]
    accepted_bags: list[str] = field(default_factory=list)
    empty_bags: list[str] = field(default_factory=list)       # 已到件但无观测
    set_aside: list[str] = field(default_factory=list)        # 已交给别的柜
    rejected: list[tuple[str, str]] = field(default_factory=list)  # (来源, 原因)
    sheet: list[dict] = field(default_factory=list)           # 交接单（成功时）
    individual: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)          # 失败原因（凑不齐时）

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "lesson": self.lesson,
            "conditions": self.conditions,
            "accepted_bags": self.accepted_bags,
            "empty_bags": self.empty_bags,
            "set_aside": self.set_aside,
            "rejected": [{"source": s, "reason": r} for s, r in self.rejected],
            "sheet": self.sheet,
            "individual": {c: [list(p) for p in ps] for c, ps in self.individual.items()},
            "reasons": self.reasons,
        }


def _key(identity: dict) -> tuple:
    return tuple(sorted(identity.items()))


def find_controls(obs: list[Obs], target: str) -> list[Pair]:
    """为条件 target 找全部对照对（分属两袋；同位置同配置；其余条件全同，
    该位与实际结果都相反）。同时改了两项的成功、失败各一条不算对照。"""
    pairs: list[Pair] = []
    for i in range(len(obs)):
        for j in range(i + 1, len(obs)):
            a, b = obs[i], obs[j]
            if a.bag_id == b.bag_id:
                continue                       # 出证要交两袋原件
            if a.location_key != b.location_key or a.config_key != b.config_key:
                continue                       # 须同一位置、同一配置
            if set(a.values) != set(b.values):
                continue
            diffs = {k for k in a.values if a.values[k] != b.values[k]}
            if diffs != {target}:
                continue                       # 只允许这一位相反
            if a.result == b.result:
                continue                       # 实际结果也须相反
            pairs.append(Pair(target, a, b))
    pairs.sort(key=lambda p: (p.bags, p.first.uid, p.second.uid))
    return pairs


def _lex_min_assignment(conditions: list[str],
                        candidates: dict[str, list[Pair]]) -> list[Pair] | None:
    """按委托条件次序取不共用袋、字典序第一的整套配对。"""
    chosen: list[Pair] = []
    used: set[str] = set()

    def dfs(i: int) -> bool:
        if i == len(conditions):
            return True
        for pair in candidates[conditions[i]]:
            b1, b2 = pair.bags
            if b1 in used or b2 in used:
                continue                       # 一袋只能付给一个岗一次
            used.update((b1, b2))
            chosen.append(pair)
            if dfs(i + 1):
                return True
            chosen.pop()
            used.discard(b1)
            used.discard(b2)
        return False

    return list(chosen) if dfs(0) else None


def _explain(conditions: list[str], candidates: dict[str, list[Pair]]) -> list[str]:
    """凑不齐时交待：哪些条件单独有对照、为何按已到件不能同时交。"""
    reasons: list[str] = []
    empty = [c for c in conditions if not candidates[c]]
    for c in conditions:
        if candidates[c]:
            pairs = "、".join(f"({a},{b})" for a, b in (p.bags for p in candidates[c]))
            reasons.append(f"条件 {c} 单独有对照：{pairs}")
        else:
            reasons.append(f"条件 {c} 在已到件中没有任何对照")
    if empty:
        reasons.append(f"条件 {'、'.join(empty)} 缺对照，整项委托按已到件交不齐")
        return reasons
    entangled = []
    for x in range(len(conditions)):
        for y in range(x + 1, len(conditions)):
            c1, c2 = conditions[x], conditions[y]
            if _lex_min_assignment([c1, c2], candidates) is None:
                common = sorted(
                    {b for p in candidates[c1] for b in p.bags}
                    & {b for p in candidates[c2] for b in p.bags}
                )
                entangled.append(
                    f"条件 {c1} 与 {c2} 各自的对照都必经袋 {'、'.join(common)}，"
                    "一袋只能付给一个岗一次"
                )
    if entangled:
        reasons.extend(entangled)
    else:
        reasons.append("各条件单独均有对照，但穷举全部组合后不存在不共用袋的整套配对")
    return reasons


def audit_commission(bags: list[tuple[str, dict]], commission: dict) -> AuditReport:
    """返检室按委托配单。bags 为 (来源名, 袋)；commission 含必须出证的
    条件名（有序）与已交给别的柜的袋号。凑不齐就不拆任何袋，委托保留。"""
    if commission.get("schema") != COMMISSION_SCHEMA:
        raise LessonError(
            f"委托格式应为 {COMMISSION_SCHEMA!r}，实际 {commission.get('schema')!r}")
    conditions = list(commission.get("conditions") or [])
    if not conditions:
        raise LessonError("委托没有列出必须出证的条件名")
    lesson_ref = commission.get("lesson")
    if not lesson_ref:
        raise LessonError("委托没有指明课程（lesson）")
    unavailable = set(commission.get("unavailable_bags") or [])

    report = AuditReport(False, str(lesson_ref), conditions)

    # ---- 验收：只收确实收到且封缄完好的袋；电子拷贝不算新物证 --------------
    accepted: list[dict] = []
    seen_ids: set[str] = set()
    seen_uids: set[str] = set()
    for source, bag in bags:
        problems = verify_bag(bag)
        if problems:
            report.rejected.append((source, "；".join(problems)))
            continue
        bag_id = bag["bag_id"]
        lesson = bag.get("lesson", {})
        if lesson_ref not in (lesson.get("name"), lesson.get("fingerprint")):
            report.rejected.append((source, f"袋 {bag_id} 属于课程 {lesson.get('name')!r}，"
                                            f"不在本委托 {lesson_ref!r} 内"))
            continue
        uids = [o.get("uid") for o in bag.get("observations", [])]
        if bag_id in seen_ids or any(uid in seen_uids for uid in uids):
            report.rejected.append(
                (source, f"袋 {bag_id} 是已收实录的电子拷贝，不算新物证"))
            continue
        if bag_id in unavailable:
            report.set_aside.append(bag_id)    # 已交给别的柜，本委托不可用
            seen_ids.add(bag_id)
            seen_uids.update(uids)
            continue
        seen_ids.add(bag_id)
        seen_uids.update(uids)
        accepted.append(bag)
        if bag.get("observations"):
            report.accepted_bags.append(bag_id)
        else:
            report.empty_bags.append(bag_id)

    # ---- 汇总观测，逐条件找对照 -------------------------------------------
    obs: list[Obs] = []
    for bag in accepted:
        for o in bag.get("observations", []):
            loc = o["location"]
            obs.append(Obs(
                bag["bag_id"], o["uid"],
                (loc["entry"], loc["function"], loc["pc"]),
                _key(bag["config"]),
                {k: bool(v) for k, v in o["values"].items()},
                bool(o["result"]),
            ))
    universe = set(obs[0].values) if obs else set()
    if obs:
        unknown = [c for c in conditions if c not in universe]
        if unknown:
            report.reasons.append(f"委托条件 {'、'.join(unknown)} 不在本课登记的条件内")
            return report

    candidates = {c: find_controls(obs, c) for c in conditions}
    report.individual = {c: [p.bags for p in candidates[c]] for c in conditions}

    assignment = _lex_min_assignment(conditions, candidates)
    if assignment is None:
        report.reasons.extend(_explain(conditions, candidates))
        report.reasons.append("未拆任何袋；委托保留，待到件变化后重新配单")
        return report

    # ---- 交接单：每对指回两次真正的观察 ------------------------------------
    report.ok = True
    for pair in assignment:
        held = {k: v for k, v in pair.first.values.items() if k != pair.condition}
        report.sheet.append({
            "condition": pair.condition,
            "bags": list(pair.bags),
            "observations": [
                {"bag": o.bag_id, "uid": o.uid, "values": o.values, "result": o.result}
                for o in (pair.first, pair.second)
            ],
            "held": held,
            "flipped": {pair.condition: [pair.first.values[pair.condition],
                                         pair.second.values[pair.condition]]},
            "results": [pair.first.result, pair.second.result],
        })
    return report
