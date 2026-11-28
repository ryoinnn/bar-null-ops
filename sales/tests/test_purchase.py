"""仕入（NOS → 伝票 → Asana）の計算と冪等性。値は架空（実際の価格・取引は git に入れない）。"""

from datetime import date

import pytest

from barnull_sales.purchase import (
    COLUMNS,
    NosFormatError,
    Totals,
    check_totals,
    fetch_range,
    group,
    parse_data,
    parse_rows,
    rule_name,
)
from barnull_sales.purchase_asana import sync


def row(status="出荷確定（完納）", d="2026/11/12", voucher="V1", order="O1", code="C1", name="テスト ウイスキー ４０°７００ｍｌ",
        cat="ウイスキー", ordered=2, qty=2, price=1000, amount=None):
    amount = qty * price if amount is None else amount
    return [status, d, voucher, order, "490000", code, name, cat, "6", "700ml", "バラ", str(ordered), str(qty),
            f"{price:,}", f"{amount:,}"]


ROWS = [
    row(),
    row(voucher="V1", code="C2", name="テスト ひげ茶 １．５Ｌ", cat="飲料", ordered=4, qty=4, price=250),
    row(voucher="V2", d="2026/11/13", code="C3", name="※テスト ジン ４５°７００ｍｌ", cat="スピリッツ", ordered=3, qty=1,
        price=3000, status="出荷確定（欠品有）"),
    row(voucher="R1", d="2026/11/14", order="", code="C2", name="テスト ひげ茶 １．５Ｌ", cat="飲料", ordered=-2, qty=-2,
        price=250),
]


def vouchers():
    return group(parse_rows(list(COLUMNS), ROWS))


def test_group_tax_and_returns():
    v = {x.voucher: x for x in vouchers()}
    assert v["V1"].net == 3000 and v["V1"].tax == 200 + 80 and v["V1"].gross == 3280
    assert v["V1"].record_id == "P-20261112-V1"
    assert v["V2"].shortage and v["V2"].qty == 1 and v["V2"].tax == 300
    assert v["R1"].net == -500 and v["R1"].tax == -40       # 返品はマイナス、端数は0の側へ
    assert v["R1"].order_nos == ""


def test_columns_by_name_and_format_error():
    header = list(reversed(COLUMNS))
    lines = parse_rows(header, [list(reversed(r)) for r in ROWS])
    assert lines[0].amount == 2000 and lines[0].nos_category == "ウイスキー"
    with pytest.raises(NosFormatError):
        parse_rows(["ステータス", "取引日"], [["x", "2026/11/12"]])


def test_fetch_range():
    assert fetch_range(date(2026, 11, 15)) == (date(2026, 11, 1), date(2026, 11, 15))
    assert fetch_range(date(2026, 11, 3)) == (date(2026, 10, 1), date(2026, 11, 3))
    assert fetch_range(date(2026, 1, 5)) == (date(2025, 12, 1), date(2026, 1, 5))
    assert fetch_range(date(2026, 11, 15), date(2026, 8, 1))[0] == date(2026, 8, 1)


def test_check_totals():
    vs = vouchers()
    net = sum(v.net for v in vs)
    tax = sum(v.tax for v in vs)
    assert check_totals(vs, Totals(net, tax + 2, net + tax + 2)) == []
    assert check_totals(vs, Totals(net + 1, tax, 0))
    assert check_totals(vs, None)


def test_notes_roundtrip():
    v = vouchers()[0]
    data = parse_data(v.notes({"C1": "テストウイスキー"}))
    assert [d[0] for d in data] == ["C1", "C2"] and data[0][5] == 2000
    assert "テストウイスキー × 2" in v.notes({"C1": "テストウイスキー"})


def test_rule_name():
    assert rule_name("クエルボ１８００アネホ ４０°７５０ｍｌ") == "クエルボ1800アネホ"
    assert rule_name("※スタンダード ゾンビ ３００ｍｌ １８０－９６") == "スタンダード ゾンビ"
    assert rule_name("コカ コーラペット ５００ｍｌ") == "コカ コーラ"


class FakeTracker:
    def __init__(self):
        self.tasks = {}
        self.writes = 0

    def list_tasks(self):
        return [dict(t, gid=g) for g, t in self.tasks.items()]

    def upsert(self, gid, name, values, notes, section):
        self.writes += 1
        if gid is None:
            gid = f"g{len(self.tasks) + 1}"
            self.tasks[gid] = {}
        t = self.tasks[gid]
        t.update(values)
        t["name"] = name
        t["section"] = section
        if notes is not None:
            t["notes"] = notes
        return gid


def test_sync_idempotent_and_exclusion():
    tr = FakeTracker()
    asked = []

    def suggest(items):
        asked.append(dict(items))
        return {k: "名" + k for k in items}, True

    st = sync(tr, vouchers(), "2026-11-01", "2026-11-15", suggest)
    assert st.created == 3 and len(st.new_items) == 3 and asked[0].keys() == {"C1", "C2", "C3"}
    masters = [t for t in tr.tasks.values() if t["record_id"].startswith("M-")]
    assert {m["m_status"] for m in masters} == {"案（自動）"} and all("business_date" not in m for m in masters)

    # 2回目: 何も変わらない（書き込みなし、名前も聞かない）
    w = tr.writes
    st = sync(tr, vouchers(), "2026-11-01", "2026-11-15", suggest)
    assert (st.created, st.updated, st.unchanged) == (0, 0, 3) and tr.writes == w and len(asked) == 1

    # 本人が表示名を直して確認済みにした → 次の取り込みで伝票の要約に反映され、マスタは上書きしない
    m1 = next(t for t in tr.tasks.values() if t["record_id"] == "M-C1")
    m1.update(display_name="ウイスキーA", m_status="確認済み")
    st = sync(tr, vouchers(), "2026-11-01", "2026-11-15", suggest)
    assert st.updated == 1 and m1["display_name"] == "ウイスキーA"
    assert "ウイスキーA" in next(t for t in tr.tasks.values() if t["record_id"] == "P-20261112-V1")["summary"]

    # NOS から V2 が消えた → 対象外（期間外の伝票は触らない）
    rest = [v for v in vouchers() if v.voucher != "V2"]
    st = sync(tr, rest, "2026-11-01", "2026-11-15", suggest)
    v2 = next(t for t in tr.tasks.values() if t["record_id"] == "P-20261113-V2")
    assert st.excluded == 1 and v2["p_status"] == "対象外" and v2["section"] == "対象外"
    st = sync(tr, [], "2026-11-14", "2026-11-15", suggest)
    assert st.excluded == 1   # R1 だけ（V1 は期間外）


def test_moved_voucher_is_excluded_even_before_range():
    """NOS で取引日が変わった伝票: 新しい日付で作り、古い方は取り込み期間の前でも対象外にする（二重計上しない）。"""
    tr = FakeTracker()
    suggest = lambda items: ({k: k for k in items}, True)  # noqa: E731
    sync(tr, group(parse_rows(list(COLUMNS), [row(d="2026/10/31", voucher="V9"), row(d="2026/10/30", voucher="V8")])),
         "2026-10-01", "2026-10-31", suggest)

    moved = group(parse_rows(list(COLUMNS), [row(d="2026/11/02", voucher="V9")]))
    st = sync(tr, moved, "2026-11-01", "2026-11-15", suggest)
    by = {t["record_id"]: t for t in tr.tasks.values()}
    assert st.created == 1 and st.excluded == 1
    assert by["P-20261031-V9"]["p_status"] == "対象外" and by["P-20261102-V9"]["p_status"] != "対象外"
    assert by["P-20261030-V8"].get("p_status") != "対象外"   # 期間の前で、伝票番号も違うものは触らない


def test_unknown_category_is_review():
    rows = [row(cat="新しいカテゴリ")]
    v = group(parse_rows(list(COLUMNS), rows))
    tr = FakeTracker()
    st = sync(tr, v, "2026-11-01", "2026-11-30", lambda items: ({k: k for k in items}, True))
    assert st.review and next(t for t in tr.tasks.values() if t["record_id"].startswith("P-"))["section"] == "要確認"


def test_rename_drafts_keeps_confirmed():
    tr = FakeTracker()
    sync(tr, vouchers(), "2026-11-01", "2026-11-15", lambda items: ({k: "規則" + k for k in items}, False))
    next(t for t in tr.tasks.values() if t["record_id"] == "M-C1").update(display_name="本人の名前", m_status="確認済み")
    st = sync(tr, vouchers(), "2026-11-01", "2026-11-15", lambda items: ({k: "AI" + k for k in items}, True),
              rename_drafts=True)
    names = {t["record_id"]: t["display_name"] for t in tr.tasks.values() if t["record_id"].startswith("M-")}
    assert names == {"M-C1": "本人の名前", "M-C2": "AIC2", "M-C3": "AIC3"} and st.renamed == 2
    assert "AIC2" in next(t for t in tr.tasks.values() if t["record_id"] == "P-20261112-V1")["notes"]


def test_run_result_exit_codes():
    from barnull_sales.purchase_run import RunResult

    assert RunResult(True, "").exit_code == 0
    assert RunResult(True, "", review=True).exit_code == 3
    assert RunResult(False, "").exit_code == 2


def test_purchase_slack_off_by_default():
    from barnull_sales.config import PurchaseConfig

    assert PurchaseConfig().slack is False


def test_suggest_names_in_batches(monkeypatch):
    """表示名の案は 25 件ずつ頼む（多いと応答が切れる）。1回失敗しても、ほかの回の案は使う"""
    from barnull_sales import purchase_names as pn
    calls = []

    def fake_api(part, api_key, model):
        calls.append(len(part))
        if len(calls) == 2:
            raise ValueError("切れた")
        return {it["id"]: f"案{it['id']}" for it in part}

    monkeypatch.setattr(pn, "_via_api", fake_api)
    monkeypatch.setattr(pn, "_via_claude_code", lambda part, model: (_ for _ in ()).throw(RuntimeError("無い")))
    items = {f"k{i}": f"商品{i}" for i in range(60)}
    got, used = pn.suggest_names(items, api_key="x", model="m")
    assert calls == [25, 25, 10] and not used, "1回でも規則の名前になれば、使えなかったと知らせる"
    claude = [k for k, v in got.items() if v.startswith("案")]
    assert len(claude) == 35 and len(got) == 60, "成功した回の分は Claude の案、失敗した回の分は規則の名前"
    assert all(got[k] == pn.rule_name(items[k]) for k in got if k not in claude)


def test_suggest_names_keeps_same_brand_in_one_batch(monkeypatch):
    """度数違いの同じ銘柄は同じ回に入る（度数を残すかの判断は同じ回の中でしかできない）"""
    from barnull_sales import purchase_names as pn
    seen = []
    monkeypatch.setattr(pn, "_via_api", lambda part, api_key, model: seen.append([it["name"] for it in part]) or {})
    items = {"a": "甲20° 鏡月グリーン", **{f"x{i}": f"ア商品{i:02d}" for i in range(30)}, "b": "甲25° 鏡月グリーン"}   # 並べ替えないと別の回になる位置
    pn.suggest_names(items, api_key="x", model="m")
    assert any({"甲20° 鏡月グリーン", "甲25° 鏡月グリーン"} <= set(batch) for batch in seen)
