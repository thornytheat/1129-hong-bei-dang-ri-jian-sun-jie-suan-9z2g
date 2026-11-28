from dataclasses import replace

import pytest

from bakerylot.drawer_close.contracts import MarkdownWindow, RecordError
from bakerylot.drawer_close.service import (
    inspect_windows,
    settle_markdown_lots,
    net_revenue_summary,
    select_estimator,
)
from bakerylot.leftover_curve.contracts import DailyFinish


SKU = "蜂蜜燕麦"
DAY = 28


def history_row(lot, day, station, *, late_sales, remaining=20, minutes=60,
                full_price=0, censored=0, observed_day=None, sku=SKU):
    return DailyFinish.parse({
        "historical_lot": lot,
        "day": day,
        "station": station,
        "sku": sku,
        "remaining": remaining,
        "minutes": minutes,
        "late_sales": late_sales,
        "daypart": day % 7,
        "rain_mm": 0.0,
        "censored": censored,
        "observed_day": observed_day if observed_day is not None else day,
        "full_price": full_price,
    })


def local_rows(prefix="L", low=10):
    """本柜普通训练样本，销量稳定在低位。"""
    return [
        history_row(f"{prefix}-{i:02}", i, "本柜", late_sales=low + (i % 3), remaining=24, minutes=70)
        for i in range(1, 9)
    ]


def holdout_rows(prefix="H"):
    """本柜留出的可核实全程原价炉次。"""
    return [
        history_row(f"{prefix}-a", 20, "本柜", late_sales=18, remaining=22, minutes=80, full_price=1),
        history_row(f"{prefix}-b", 21, "本柜", late_sales=16, remaining=20, minutes=70, full_price=1),
        history_row(f"{prefix}-c", 22, "本柜", late_sales=19, remaining=24, minutes=90, full_price=1),
    ]


def borrowed_rows(prefix="B", low=4):
    """别柜同品样本，客流分布偏低，借样后会低估本柜销量。"""
    return [
        history_row(f"{prefix}-{i:02}", i, "别柜", late_sales=low + (i % 2), remaining=18, minutes=50)
        for i in range(1, 9)
    ]


def window(lot="炉-X", start_min=1105):
    return MarkdownWindow(lot=lot, day=DAY, start_min=start_min)


class FakeTicket:
    def __init__(self, lot="炉-X", station="本柜", sku=SKU, price=1000,
                 arrival_min=1000, shelf_minutes=230):
        self.lot = lot
        self.station = station
        self.sku = sku
        self.price_cents = price
        self.arrival_min = arrival_min
        self.shelf_minutes = shelf_minutes


def closure(slip, lot, units, list_cents, charged_cents, state="对账通过", untendered=None):
    if untendered is None:
        untendered = units * list_cents - charged_cents
    return {"slip": slip, "lot": lot, "state": state, "net_cents": charged_cents,
            "units": units, "untendered": untendered, "voucher_cents": 0}


def test_window_contract_round_trip():
    doc = {"lot": "炉-1", "day": 28, "start_min": 1105}
    entry = MarkdownWindow.parse(doc)
    assert entry.evidence() == doc
    assert MarkdownWindow.parse(entry.evidence()) == entry


def test_window_rejection_is_isolated():
    bad = {"lot": "炉-1", "day": 28, "start_min": "x"}
    good = {"lot": "炉-2", "day": 28, "start_min": 1100}
    intake = inspect_windows([bad, good])
    assert intake.accepted_count == 1
    assert intake.records[0].lot == "炉-2"
    assert intake.rejected[0].field == "start_min"
    assert intake.rejected[0].reason == "NUMBER_INVALID"


def test_no_full_price_holdout_is_unknown():
    history = tuple(local_rows())
    assert select_estimator(history, DAY, SKU, "本柜") is None


def test_borrowed_sample_that_worsens_underestimate_is_rejected():
    history = tuple(local_rows() + holdout_rows() + borrowed_rows())
    estimator = select_estimator(history, DAY, SKU, "本柜")
    assert estimator is not None
    assert estimator.source == "本柜样本"
    assert estimator.local_under < estimator.borrowed_under


def test_borrowed_sample_is_used_when_it_cuts_underestimate():
    # 本柜训练样本把销量压得很低，借柜样本更贴近留出实际。
    weak_local = local_rows(low=2)
    strong_borrow = borrowed_rows(low=15)
    history = tuple(weak_local + holdout_rows() + strong_borrow)
    estimator = select_estimator(history, DAY, SKU, "本柜")
    assert estimator is not None
    assert estimator.source == "借柜样本"
    assert estimator.borrowed_under < estimator.local_under


def test_late_full_price_holdout_never_enters_replay():
    # observed_day 达到业务日的留出炉次被双重截断排除，等价于无可比回放。
    late_holdout = [replace(row, observed_day=DAY) for row in holdout_rows("LATE")]
    history = tuple(local_rows() + borrowed_rows() + late_holdout)
    assert select_estimator(history, DAY, SKU, "本柜") is None


def test_censored_full_price_row_is_not_a_valid_control():
    censored = [replace(row, censored=1) for row in holdout_rows("C")]
    history = tuple(local_rows() + borrowed_rows() + censored)
    assert select_estimator(history, DAY, SKU, "本柜") is None


def test_confirmed_net_revenue_subtracts_expected_list_income():
    history = tuple(local_rows() + holdout_rows() + borrowed_rows())
    ticket = FakeTicket()
    stock = {"sellable": 20, "variance": 0}
    ledger = {"markdown_sale": 3}
    closures = [closure("P-1", "炉-X", 3, 1000, 2400)]
    rows = settle_markdown_lots(
        history, cut_day=DAY, windows=[window()], tickets=[ticket],
        stock_by_lot={"炉-X": stock}, ledger_by_lot={"炉-X": ledger}, closures=closures,
    )
    row, = rows
    assert row["状态"] == "净收益已确认"
    assert row["折价流水件数"] == row["已对账收据件数"] == 3
    assert row["已对账实收（分）"] == 2400
    assert row["预计原价收入（分）"] == row["预计原价销量"] * 1000
    assert row["折价净收益（分）"] == 2400 - row["预计原价收入（分）"]
    summary = net_revenue_summary(rows)
    assert summary["已确认炉次"] == 1 and summary["暂不确认炉次"] == 0
    assert summary["确认净收益合计（分）"] == row["折价净收益（分）"]


def test_unit_mismatch_holds_net_revenue_unconfirmed():
    history = tuple(local_rows() + holdout_rows())
    ticket = FakeTicket()
    ledger = {"markdown_sale": 3}
    # 收据只有 2 件且已对账，与流水 3 件不符。
    closures = [closure("P-1", "炉-X", 2, 1000, 1600)]
    rows = settle_markdown_lots(
        history, cut_day=DAY, windows=[window()], tickets=[ticket],
        stock_by_lot={"炉-X": {"sellable": 20, "variance": 0}},
        ledger_by_lot={"炉-X": ledger}, closures=closures,
    )
    row, = rows
    assert row["状态"] == "折价流水与收据件数不符"
    assert row["折价净收益（分）"] is None
    assert net_revenue_summary(rows)["暂不确认炉次"] == 1


def test_unreconciled_receipt_does_not_count_toward_take():
    history = tuple(local_rows() + holdout_rows())
    ticket = FakeTicket()
    ledger = {"markdown_sale": 3}
    closures = [closure("P-1", "炉-X", 3, 1000, 2400, state="超出折价授权")]
    row, = settle_markdown_lots(
        history, cut_day=DAY, windows=[window()], tickets=[ticket],
        stock_by_lot={"炉-X": {"sellable": 20, "variance": 0}},
        ledger_by_lot={"炉-X": ledger}, closures=closures,
    )
    assert row["状态"] == "折价流水与收据件数不符"
    assert row["已对账收据件数"] == 0 and row["已对账实收（分）"] == 0


def test_unknown_estimator_leaves_net_revenue_unknown():
    history = tuple(local_rows())  # 无 full_price 留出
    ticket = FakeTicket()
    ledger = {"markdown_sale": 3}
    closures = [closure("P-1", "炉-X", 3, 1000, 2400)]
    row, = settle_markdown_lots(
        history, cut_day=DAY, windows=[window()], tickets=[ticket],
        stock_by_lot={"炉-X": {"sellable": 20, "variance": 0}},
        ledger_by_lot={"炉-X": ledger}, closures=closures,
    )
    assert row["状态"] == "原价销量未知"
    assert row["预计原价销量"] is None and row["折价净收益（分）"] is None


def test_missing_ticket_background_is_unconfirmed():
    history = tuple(local_rows() + holdout_rows())
    ledger = {"markdown_sale": 3}
    closures = [closure("P-1", "炉-幽灵", 3, 1000, 2400)]
    row, = settle_markdown_lots(
        history, cut_day=DAY, windows=[window("炉-幽灵")], tickets=[],
        stock_by_lot={}, ledger_by_lot={"炉-幽灵": ledger}, closures=closures,
    )
    assert row["状态"] == "缺少炉次可售背景"
    assert row["折价净收益（分）"] is None


def test_window_lots_are_processed_in_deterministic_order():
    history = tuple(local_rows() + holdout_rows())
    ticket_a, ticket_b = FakeTicket("炉-A"), FakeTicket("炉-B")
    windows = [window("炉-B"), window("炉-A")]
    rows = settle_markdown_lots(
        history, cut_day=DAY, windows=windows,
        tickets=[ticket_a, ticket_b],
        stock_by_lot={"炉-A": {"sellable": 20, "variance": 0}, "炉-B": {"sellable": 20, "variance": 0}},
        ledger_by_lot={}, closures=[],
    )
    assert [row["炉次"] for row in rows] == ["炉-A", "炉-B"]
