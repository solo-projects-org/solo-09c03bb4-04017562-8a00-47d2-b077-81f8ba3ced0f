"""金额单位校核判定引擎。

规则
----
1. 同一企业、同一会计口径下，每张表统一使用 元 / 千元 / 万元 中的一种。
2. 两张表存在同月同科目记录时，换算后的元值必须相等：
       amount_a * unit_a = amount_b * unit_b
   两边均为 0 的记录不构成单位约束（不传递单位）。
3. 同月同科目关系（含双零记录）把表连成表组（连通分量），关联表一起核对。
   组内再按非零换算约束划分**约束子组**：双零只连组、不传递单位，
   各子组的可行单位取值相互独立，整组可行组合数 = 各子组可行数之积。
   组合数只精确计数，不逐个展开（几十张表只靠双零相连时组合数是天文数字）。
4. 整组只剩唯一一种单位搭配时，才放行组内各表的元值 CSV 下载，并列出依据；
   - 无解（约束矛盾 / 核实单位与换算约束冲突）：整组停供，列出冲突依据；
   - 多解（单位无法唯一确定）：整组暂不供数，给出准确组合数与各子组
     可行搭配，等待人工核实。
5. 独立表（与任何表都没有同月同科目关系）：已核实单位即唯一，可下载；
   未核实时三种单位都可行，暂不供数。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from typing import Iterable

from .csv_utils import fraction_to_decimal

UNIT_FACTORS: dict[str, int] = {"元": 1, "千元": 1000, "万元": 10000}
UNITS = tuple(UNIT_FACTORS.keys())
_ALLOWED_FACTORS = frozenset(Fraction(v) for v in UNIT_FACTORS.values())
_FACTOR_TO_UNIT = {Fraction(v): k for k, v in UNIT_FACTORS.items()}


@dataclass
class Row:
    table_no: str
    month: str
    subject: str
    amount: Fraction


@dataclass
class Edge:
    table_a: str
    table_b: str
    month: str
    subject: str
    amount_a: Fraction
    amount_b: Fraction
    ratio: Fraction          # unit_a / unit_b = amount_b / amount_a
    both_zero: bool = False
    conflict: bool = False   # 零/非零、符号相反对不上的硬冲突边


@dataclass
class ComponentOptions:
    """约束子组：表组内由非零换算约束相连的一部分表。

    子组之间仅由两边均为零的同月同科目记录相连（或根本无关联），
    单位取值互不影响。options 是该子组的可行单位搭配，最多 3 种
    （与 元/千元/万元 三种候选单位一一对应），不随子组数量相乘展开。
    """
    tables: list[str]
    options: list[dict[str, str]] = field(default_factory=list)


@dataclass
class Group:
    group_no: int
    tables: list[str]
    status: str              # determined / undetermined / conflict
    units: dict[str, str] = field(default_factory=dict)
    basis: list[str] = field(default_factory=list)
    edges: list[Edge] = field(default_factory=list)
    combo_count: int = 0     # 整组可行组合总数 = 各约束子组可行数之积（不展开）
    components: list[ComponentOptions] = field(default_factory=list)


@dataclass
class EvalResult:
    groups: list[Group]
    table_group: dict[str, int]
    table_status: dict[str, str]
    table_units: dict[str, str]
    table_basis: dict[str, list[str]]


def _rows_from_db(raw_rows: Iterable) -> list[Row]:
    rows = []
    for r in raw_rows:
        rows.append(Row(
            table_no=r["table_no"], month=r["month"], subject=r["subject"],
            amount=Fraction(r["amount_num"]),
        ))
    return rows


def _fmt_pair_key(month: str, subject: str) -> str:
    return f"{month} / {subject}"


def evaluate(raw_rows: Iterable, verified: dict[str, str]) -> EvalResult:
    rows = _rows_from_db(raw_rows)
    tables = sorted({r.table_no for r in rows})

    # 1) 同月同科目建边 -----------------------------------------------------
    index: dict[tuple[str, str], list[Row]] = {}
    for r in rows:
        index.setdefault((r.month, r.subject), []).append(r)

    edges: list[Edge] = []
    edge_map: dict[tuple[str, str], Edge] = {}
    pair_problems: list[tuple[str, str, str]] = []   # (表A, 表B, 冲突说明)

    for (month, subject), grp in sorted(index.items()):
        by_table = {r.table_no: r for r in grp}
        tlist = sorted(by_table)
        for i in range(len(tlist)):
            for j in range(i + 1, len(tlist)):
                ta, tb = tlist[i], tlist[j]
                ra, rb = by_table[ta], by_table[tb]
                key = (ta, tb)
                if ra.amount == 0 and rb.amount == 0:
                    # 两边均为零：只连组，不构成单位约束
                    edges.append(Edge(ta, tb, month, subject,
                                      ra.amount, rb.amount, Fraction(0),
                                      both_zero=True))
                    continue
                if ra.amount == 0 or rb.amount == 0:
                    pair_problems.append((ta, tb, (
                        f"{_fmt_pair_key(month, subject)}：{ta} 原金额 "
                        f"{fraction_to_decimal(ra.amount)} 与 {tb} 原金额 "
                        f"{fraction_to_decimal(rb.amount)} 一边为零、一边非零，"
                        "任何单位换算都不可能相等"
                    )))
                    edges.append(Edge(ta, tb, month, subject, ra.amount,
                                      rb.amount, Fraction(0), conflict=True))
                    continue
                if ra.amount * rb.amount < 0:
                    pair_problems.append((ta, tb, (
                        f"{_fmt_pair_key(month, subject)}：{ta} 原金额 "
                        f"{fraction_to_decimal(ra.amount)} 与 {tb} 原金额 "
                        f"{fraction_to_decimal(rb.amount)} 符号相反，"
                        "正数单位换算无法相等"
                    )))
                    edges.append(Edge(ta, tb, month, subject, ra.amount,
                                      rb.amount, Fraction(0), conflict=True))
                    continue
                ratio = rb.amount / ra.amount          # unit_a / unit_b
                if key in edge_map:
                    if edge_map[key].ratio != ratio:
                        old = edge_map[key]
                        pair_problems.append((ta, tb, (
                            f"{_fmt_pair_key(old.month, old.subject)} 与 "
                            f"{_fmt_pair_key(month, subject)} 对 {ta}/{tb} "
                            f"推出的单位比不一致：{_ratio_str(old.ratio)} vs "
                            f"{_ratio_str(ratio)}"
                        )))
                    # 同样的约束再次出现，保留一条边即可，零边另计
                    continue
                e = Edge(ta, tb, month, subject, ra.amount, rb.amount, ratio)
                edge_map[key] = e
                edges.append(e)

    # 2) 并查集建表组：所有同月同科目关系（含双零）都参与连组 ----------------
    parent = {t: t for t in tables}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        parent[find(a)] = find(b)

    for e in edges:
        union(e.table_a, e.table_b)

    comp: dict[str, list[str]] = {}
    for t in tables:
        comp.setdefault(find(t), []).append(t)

    # 换算约束图：只含非零、非冲突边（双零边不传递单位）
    adj: dict[str, list[Edge]] = {t: [] for t in tables}
    for e in edges:
        if not e.both_zero and not e.conflict:
            adj[e.table_a].append(e)
            adj[e.table_b].append(e)

    groups: list[Group] = []
    table_group: dict[str, int] = {}
    table_status: dict[str, str] = {}
    table_units: dict[str, str] = {}
    table_basis: dict[str, list[str]] = {}

    for gi, (_, members) in enumerate(sorted(comp.items(),
                                             key=lambda kv: sorted(kv[1])[0]),
                                      start=1):
        members = sorted(members)
        member_set = set(members)
        for t in members:
            table_group[t] = gi

        comp_edges = [e for e in edges
                      if e.table_a in member_set and e.table_b in member_set]
        group = Group(group_no=gi, tables=members, status="undetermined",
                      edges=comp_edges)

        # 结构性矛盾（零/非零、符号、比率不一致）
        problems = [msg for (ta, tb, msg) in pair_problems
                    if ta in member_set and tb in member_set]
        if problems:
            group.status = "conflict"
            group.basis = problems
            _record(group, table_status, table_units, table_basis)
            groups.append(group)
            continue

        # 3) 约束子组：双零只连组不传递单位，非零换算约束把组再分成子组 ------
        sub_groups = _constraint_components(members, adj)

        # 4) 每个子组独立枚举根表三种单位做比率传播（每子组 ≤3 种可行） ------
        components: list[ComponentOptions] = []
        propagation_msg = ""
        for sub in sub_groups:
            opts, propagation_msg = _propagate_options(sub, adj)
            if propagation_msg:
                break
            components.append(ComponentOptions(
                tables=sub,
                options=[{t: _FACTOR_TO_UNIT[f] for t, f in option.items()}
                         for option in opts],
            ))
        if propagation_msg:
            group.status = "conflict"
            group.basis = [propagation_msg]
            _record(group, table_status, table_units, table_basis)
            groups.append(group)
            continue

        # 5) 人工核实单位：先查单表可行性，再按子组过滤 ----------------------
        ver_bad: list[str] = []
        allowed_noted: set[tuple[str, ...]] = set()
        for comp_opt in components:
            for t in comp_opt.tables:
                if t in verified and all(o[t] != verified[t]
                                         for o in comp_opt.options):
                    ver_bad.append(
                        f"人工核实 {t} 的单位为「{verified[t]}」，"
                        "但换算约束下该单位不可行")
                    key = tuple(comp_opt.tables)
                    if key not in allowed_noted:
                        allowed_noted.add(key)
                        ver_bad.append(
                            f"子组（{'、'.join(comp_opt.tables)}）"
                            "约束允许的搭配: "
                            + _format_candidates(comp_opt.options,
                                                 comp_opt.tables))
        if ver_bad:
            group.status = "conflict"
            group.basis = ver_bad
            group.components = components
            _record(group, table_status, table_units, table_basis)
            groups.append(group)
            continue

        empty_msgs: list[str] = []
        for comp_opt in components:
            kept = [o for o in comp_opt.options
                    if all(o[t] == verified[t] for t in comp_opt.tables
                           if t in verified)]
            if not kept:
                desc = "、".join(f"{t}={verified[t]}" for t in comp_opt.tables
                                if t in verified)
                empty_msgs.append(
                    f"人工核实的单位互相矛盾（{desc}），"
                    "同一约束子组内没有任何可行搭配能同时满足")
                empty_msgs.append(
                    f"子组（{'、'.join(comp_opt.tables)}）约束允许的搭配: "
                    + _format_candidates(comp_opt.options, comp_opt.tables))
            comp_opt.options = kept
        if empty_msgs:
            group.status = "conflict"
            group.basis = empty_msgs
            group.components = components
            _record(group, table_status, table_units, table_basis)
            groups.append(group)
            continue

        group.components = components
        # 整组组合数 = 各子组可行数之积：只计数，不展开
        combo_count = 1
        for comp_opt in components:
            combo_count *= len(comp_opt.options)
        group.combo_count = combo_count

        if combo_count == 1:
            cand: dict[str, str] = {}
            for comp_opt in components:
                cand.update(comp_opt.options[0])
            group.status = "determined"
            group.units = cand
            group.basis = _build_basis(components, cand, verified, adj)
        else:
            group.status = "undetermined"
            group.basis = _undetermined_basis(components, combo_count, verified)
        _record(group, table_status, table_units, table_basis)
        groups.append(group)

    return EvalResult(groups=groups, table_group=table_group,
                      table_status=table_status, table_units=table_units,
                      table_basis=table_basis)


def _constraint_components(members: list[str],
                           adj: dict[str, list[Edge]]) -> list[list[str]]:
    """按非零换算约束边把表组划分成约束子组（双零边不参与）。"""
    member_set = set(members)
    seen: set[str] = set()
    comps: list[list[str]] = []
    for t in members:
        if t in seen:
            continue
        seen.add(t)
        stack = [t]
        comp: list[str] = []
        while stack:
            cur = stack.pop()
            comp.append(cur)
            for e in adj[cur]:
                other = e.table_b if e.table_a == cur else e.table_a
                if other in member_set and other not in seen:
                    seen.add(other)
                    stack.append(other)
        comps.append(sorted(comp))
    return comps


def _propagate_options(sub: list[str], adj: dict[str, list[Edge]]
                       ) -> tuple[list[dict[str, Fraction]], str]:
    """约束子组内枚举根表三种单位做比率传播。

    返回 (可行因子方案列表, 冲突说明)。约束自相矛盾时冲突说明非空
    （比率约束与根表取值无关，一种根单位矛盾则三种都矛盾，可直接判定）。
    每个子组最多 3 种可行方案，与三种候选单位一一对应。
    """
    root = sub[0]
    options: list[dict[str, Fraction]] = []
    for root_unit in UNITS:
        fac: dict[str, Fraction] = {root: Fraction(UNIT_FACTORS[root_unit])}
        queue = [root]
        head = 0
        while head < len(queue):
            cur = queue[head]
            head += 1
            for e in adj[cur]:
                other = e.table_b if e.table_a == cur else e.table_a
                # unit_a / unit_b = ratio
                # 当前为 A：factor_other = factor_cur / ratio
                # 当前为 B：factor_other = factor_cur * ratio
                if e.table_a == cur:
                    nxt = fac[cur] / e.ratio
                else:
                    nxt = fac[cur] * e.ratio
                if other in fac:
                    if fac[other] != nxt:
                        return [], (
                            f"{_fmt_pair_key(e.month, e.subject)}："
                            f"{e.table_a} 与 {e.table_b} 的换算约束在传播中"
                            f"矛盾（要求 {e.table_a}/{e.table_b} 单位比 = "
                            f"{_ratio_str(e.ratio)}，与既有取值冲突）"
                        )
                else:
                    fac[other] = nxt
                    queue.append(other)
        if all(f in _ALLOWED_FACTORS for f in fac.values()):
            options.append(fac)
    return options, ""


def _record(group: Group, table_status: dict, table_units: dict,
            table_basis: dict) -> None:
    for t in group.tables:
        table_status[t] = group.status
        if group.status == "determined":
            table_units[t] = group.units[t]
        table_basis[t] = group.basis


def _build_basis(components: list[ComponentOptions], cand: dict[str, str],
                 verified: dict[str, str],
                 adj: dict[str, list[Edge]]) -> list[str]:
    basis: list[str] = []
    for comp_opt in components:
        members = comp_opt.tables
        anchor = next((t for t in members if t in verified), None)
        if anchor is not None:
            basis.append(f"人工核实：{anchor} 全表统一使用「{cand[anchor]}」")
        # BFS 由锚点（或子组首张表）出发，逐条说明换算约束如何推出其余表的单位
        start = anchor or members[0]
        seen = {start}
        queue = [start]
        head = 0
        while head < len(queue):
            cur = queue[head]
            head += 1
            for e in sorted(adj[cur], key=lambda x: (x.month, x.subject)):
                other = e.table_b if e.table_a == cur else e.table_a
                if other in seen:
                    continue
                seen.add(other)
                queue.append(other)
                basis.append(
                    f"{_fmt_pair_key(e.month, e.subject)}：{e.table_a} 原金额 "
                    f"{fraction_to_decimal(e.amount_a)}、{e.table_b} 原金额 "
                    f"{fraction_to_decimal(e.amount_b)}，由元值相等推出单位比 "
                    f"{e.table_a}/{e.table_b} = {_ratio_str(e.ratio)}，"
                    f"故 {other} = {cand[other]}"
                )
        for t in members:
            if t not in verified:
                continue
            line = f"人工核实与换算约束一致：{t} = {cand[t]}"
            if line not in basis:
                basis.append(line)
        if anchor is None:
            if len(components) > 1:
                basis.append(
                    f"子组（{'、'.join(members)}）的换算约束在 元/千元/万元 "
                    "范围内仅剩一种可行组合，单位唯一确定")
            else:
                basis.append(
                    "换算约束在 元/千元/万元 范围内仅剩一种可行组合，单位唯一确定")
    if len(components) > 1:
        basis.append(
            f"本表组含 {len(components)} 个约束子组，子组之间仅由两边均为零的"
            "同月同科目记录相连，双零不传递单位；各子组独立判定后单位均唯一确定")
    return basis


def _undetermined_basis(components: list[ComponentOptions], combo_count: int,
                        verified: dict[str, str]) -> list[str]:
    hints = [f"已核实：{t} = {verified[t]}"
             for comp_opt in components for t in comp_opt.tables
             if t in verified]
    # 单张独立表：保持专门提示
    if len(components) == 1 and len(components[0].tables) == 1 and not hints:
        t = components[0].tables[0]
        return [f"{t} 与其他表没有同月同科目的关联（独立表），"
                "元、千元、万元三种取值均可能，需人工核实单位"]
    basis = hints + [
        f"现有同月同科目换算约束不足以唯一确定单位，共有 {combo_count} 种"
        "可行组合（按约束子组分别列出可行搭配，不逐个展开整组组合）:",
    ]
    free: list[str] = []
    for comp_opt in components:
        if len(comp_opt.tables) == 1 and len(comp_opt.options) == 3:
            # 无约束单表子组：合并成一行，避免几十张表时逐表罗列
            free.append(comp_opt.tables[0])
            continue
        basis.append(
            f"子组（{'、'.join(comp_opt.tables)}）有 "
            f"{len(comp_opt.options)} 种可行搭配: "
            + _format_candidates(comp_opt.options, comp_opt.tables))
    if free:
        basis.append(
            f"{'、'.join(free)} 与组内其余表之间没有非零换算约束"
            "（仅双零记录相连或无关联），每张表 元/千元/万元 均可行，互不影响")
    if len(components) > 1:
        basis.append("整组组合数 = 各约束子组可行数之积；"
                     "请对仍未唯一的子组中任一表补录核实单位后再判定。")
    else:
        basis.append("请对其中任一表补录核实单位后再判定。")
    return basis


def _ratio_str(ratio: Fraction) -> str:
    return fraction_to_decimal(ratio)


def _format_candidates(candidates: list[dict[str, str]],
                       members: list[str]) -> str:
    if not candidates:
        return "无"
    parts = [
        "{" + "，".join(f"{t}: {c[t]}" for t in members) + "}"
        for c in candidates
    ]
    return "；".join(parts)


def convert_to_yuan(amount: Fraction, unit: str) -> Fraction:
    return amount * UNIT_FACTORS[unit]
