"""解释每条通道的当日边际收益。只读取决策时的报价和车池，不参与求解。"""

from collections import Counter


def _best(table, available):
    """在可用车辆上限内选最低费用，同价时少用车。无可行报价时返回 None。"""
    return min(((v[0], n) for n, v in table.items() if n <= available), default=None)


def transfer_rows(day, kind, tables, pool, arcs, rate, deps, chosen, quality):
    """以两端各自留场最优为基准，逐条独立试调一辆。金额先按分运算再转元。

    当日净收益未计次日位置、轮休和其他通道的联动。真正的调拨由多日车队模型
    决定。窗口差额是该决策日、该车型全网的预计费用差，在各通道行重复，不能相加。
    """
    stock = Counter(c for c, k, age in pool.values() if k == kind and age < 6)
    moves = Counter(chosen.moves.values())
    local = {c: _best(table, stock[c]) for c, table in tables[0].items()}
    closed = quality.get("首日禁调预计元", "")
    opened = quality.get("全窗口可调预计元", "")
    saving = "" if "" in (closed, opened) else round(closed - opened, 2)
    rows = []
    for arc in arcs:
        src, dst = arc.origin, arc.dest
        base_src, base_dst = local[src], local[dst]
        departure = deps[0].get(dst, 0)
        has_service = departure > 0 or max(tables[0][dst], default=0) > 0
        # 和车队约束一致，赶不上最早发车时仍可调入留场，但不给当日增运收益。
        ready = arc.arrive <= departure
        after_src = _best(tables[0][src], stock[src] - 1)
        after_dst = _best(tables[0][dst], stock[dst] + int(ready))
        fee = rate * arc.km
        loss = after_src[0] - base_src[0] if after_src and base_src else None
        gain = base_dst[0] - after_dst[0] if after_dst and base_dst else None
        net = gain - loss - fee if loss is not None and gain is not None else None
        if not stock[src]:
            status = "调出无可用车"
        elif base_src is None or base_dst is None:
            status = "不调基准不可行"
        elif after_src is None:
            status = "调出后无可行报价"
        elif not has_service:
            status = "调入中心当日无班次"
        elif not ready:
            status = "晚于最早发车，仅留场"
        else:
            status = "可比较"
        rows.append(
            dict(
                决策日=day - 1,
                目标日=day,
                车型=kind,
                调出=src,
                调入=dst,
                空驶公里=arc.km,
                调拨出发分钟=arc.depart,
                抵达分钟=arc.arrive,
                调入最早发车分钟=departure if has_service else "",
                调出可用辆=stock[src],
                调入可用辆=stock[dst],
                调出不调用车=base_src[1] if base_src else "",
                调入不调用车=base_dst[1] if base_dst else "",
                调出少一车损失元=loss / 100 if loss is not None else "",
                调入多一车节省元=gain / 100 if gain is not None else "",
                调拨费元=fee / 100,
                单车当日净收益元=net / 100 if net is not None else "",
                诊断=status,
                实际调拨辆=moves[arc],
                首日禁调预计元=closed,
                全窗口可调预计元=opened,
                窗口开放首日预计节省元=saving,
            )
        )
    return rows
