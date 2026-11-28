"""每炉折价净收益。

净收益 = 折价时段已对账实收 - 该时段预计原价收入。
原价销量用尾段需求模型估计；本柜同品原价炉次不足时，可借别柜同品样本，
但借样若在本柜留出的全程原价炉次上加重低估，则沿用本柜估计；
没有可核实的留出回放时记未知。折价流水与已对账收据件数不符时，净收益暂不确认。
"""

from collections import defaultdict
from dataclasses import dataclass
from math import floor

from ..leftover_curve.analysis import chronological_sample, fit, one, points

# 估计状态
UNKNOWN = "原价销量未知"
LOCAL = "本柜样本"
BORROWED = "借柜样本"
MISMATCH = "折价流水与收据件数不符"
NO_WINDOW = "缺少炉次可售背景"
UNCONFIRMED = "净收益暂不确认"


@dataclass(frozen=True, slots=True)
class Estimator:
    source: str
    curve: object
    local_under: int | None
    borrowed_under: int | None

    def evidence(self) -> dict:
        return {
            "估计来源": self.source,
            "本柜低估件数": self.local_under,
            "借样低估件数": self.borrowed_under,
            "训练样本": self.curve.count,
        }


def _fit_local(history, cut_day, sku, station, holdout_keys):
    """仅本柜同品样本，剔除本柜留出的全程原价炉次，保证回放是样本外评估。"""
    rows = [
        row
        for row in chronological_sample(history, cut_day, product=sku)
        if row.station == station and (row.station, row.historical_lot) not in holdout_keys
    ]
    if len(rows) < 4:
        return None
    return fit(rows, cut_day, product=sku)


def _fit_borrowed(history, cut_day, sku, station):
    """借别柜同品样本；留出与本柜炉次按柜台归属天然隔离。"""
    rows = [
        row
        for row in chronological_sample(history, cut_day, product=sku)
        if row.station != station
    ]
    if len(rows) < 4:
        return None
    return fit(rows, cut_day, product=sku)


def _full_price_holdouts(history, cut_day, sku, station):
    """本柜留出的、可核实全程原价销售的历史炉次。

    只有显式 full_price=1、未删失且通过业务日/可见日双重截断的炉次才可作对照。
    """
    return [
        row
        for row in chronological_sample(history, cut_day, product=sku)
        if row.station == station and row.full_price == 1
    ]


def _under_units(curve, holdouts) -> int:
    """留出回放中，估计销量低于实际原价销量的件数总和（只计低估方向）。"""
    total = 0
    for row in holdouts:
        predicted = floor(one(curve, points(row)) + 0.5)
        total += max(0, row.late_sales - predicted)
    return total


def select_estimator(history, cut_day, sku, station):
    """按本柜留出回放选择本柜或借柜模型；无可比回放时返回未知。"""
    holdouts = _full_price_holdouts(history, cut_day, sku, station)
    holdout_keys = {(row.station, row.historical_lot) for row in holdouts}
    local_curve = _fit_local(history, cut_day, sku, station, holdout_keys)
    borrowed_curve = _fit_borrowed(history, cut_day, sku, station)
    if not holdouts:
        return None
    local_under = _under_units(local_curve, holdouts) if local_curve is not None else None
    borrowed_under = _under_units(borrowed_curve, holdouts) if borrowed_curve is not None else None
    # 借样后低估件数增加（含本柜可估而借柜不可估）就沿用本柜估计。
    if local_curve is not None and (
        borrowed_curve is None or borrowed_under >= local_under
    ):
        return Estimator(LOCAL, local_curve, local_under, borrowed_under)
    if borrowed_curve is not None and (
        local_curve is None or borrowed_under < local_under
    ):
        return Estimator(BORROWED, borrowed_curve, local_under, borrowed_under)
    return None


def markdown_lot_units(lot_ledger: dict) -> int:
    """折价时段已过账的折价销售件数（快照已去重并剔除冲突流水）。"""
    return lot_ledger.get("markdown_sale", 0)


def reconciled_markdown_receipts(closures) -> list[dict]:
    """已对账（通过且确有折价）的收据行。"""
    return [
        row
        for row in closures
        if row.get("state") == "对账通过" and row.get("untendered", 0) > 0
    ]


def lot_markdown(history, *, cut_day, window, ticket, stock, ledger_lot, closures):
    """计算单个折价炉次的净收益证据。

    window: MarkdownWindow；ticket: OvenTicket（提供原价与剩余时间背景）；
    stock: waste_reconcile.sellable 的快照行；ledger_lot: 该炉去重后的流水分桶；
    closures: batch_close 的收据对账结果。
    """
    lot = window.lot
    flow_units = markdown_lot_units(ledger_lot)
    receipt_rows = [row for row in reconciled_markdown_receipts(closures) if row.get("lot") == lot]
    receipt_units = sum(row.get("units", 0) for row in receipt_rows)
    tendered_cents = sum(row.get("net_cents", 0) for row in receipt_rows)

    base = {
        "炉次": lot,
        "折价开始分钟": window.start_min,
        "原价（分）": ticket.price_cents if ticket is not None else None,
        "折价流水件数": flow_units,
        "已对账收据件数": receipt_units,
        "已对账实收（分）": tendered_cents,
    }
    if flow_units != receipt_units:
        return {**base, "状态": MISMATCH, "估计来源": UNCONFIRMED,
                "预计原价销量": None, "预计原价收入（分）": None, "折价净收益（分）": None}
    if ticket is None or stock is None:
        return {**base, "状态": NO_WINDOW, "估计来源": UNKNOWN,
                "预计原价销量": None, "预计原价收入（分）": None, "折价净收益（分）": None}

    estimator = select_estimator(history, cut_day, ticket.sku, ticket.station)
    if estimator is None:
        return {**base, "状态": UNKNOWN, "估计来源": UNKNOWN,
                "预计原价销量": None, "预计原价收入（分）": None, "折价净收益（分）": None}

    remaining_minutes = max(0, ticket.arrival_min + ticket.shelf_minutes - window.start_min)
    vector = (float(stock["sellable"]), float(remaining_minutes),
              float(cut_day % 7), float(stock.get("rain_mm", 0.0)))
    expected_units = floor(one(estimator.curve, vector) + 0.5)
    expected_cents = expected_units * ticket.price_cents
    net_cents = tendered_cents - expected_cents
    return {
        **base,
        "状态": "净收益已确认",
        **estimator.evidence(),
        "预计原价销量": expected_units,
        "预计原价收入（分）": expected_cents,
        "折价净收益（分）": net_cents,
    }


def settle_markdown_lots(history, *, cut_day, windows, tickets, stock_by_lot, ledger_by_lot, closures, rain_mm=0.0):
    """对全部折价时段炉次汇总净收益；缺背景的炉次保留为暂不确认。"""
    ticket_by_lot: dict[str, object] = defaultdict(lambda: None)
    for ticket in tickets:
        ticket_by_lot[ticket.lot] = ticket
    results = []
    for window in sorted(windows, key=lambda item: (item.day, item.start_min, item.lot)):
        ticket = ticket_by_lot.get(window.lot)
        stock = stock_by_lot.get(window.lot)
        if stock is not None:
            stock = {**stock, "rain_mm": rain_mm}
        ledger_lot = ledger_by_lot.get(window.lot, {})
        results.append(lot_markdown(
            history, cut_day=cut_day, window=window, ticket=ticket,
            stock=stock, ledger_lot=ledger_lot, closures=closures,
        ))
    return results


def net_revenue_summary(rows: list[dict]) -> dict:
    confirmed = [row for row in rows if row["状态"] == "净收益已确认"]
    return {
        "折价炉次": len(rows),
        "已确认炉次": len(confirmed),
        "暂不确认炉次": len(rows) - len(confirmed),
        "确认净收益合计（分）": sum(row["折价净收益（分）"] for row in confirmed),
    }
