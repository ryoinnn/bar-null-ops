"""過去実績（月次損益計算書 xlsx → 記録）。金額はすべて架空。xlsx はテストの中で組み立てる（Excel と同じ形の XML）。"""

import zipfile
from pathlib import Path

import pytest

from barnull_sales import hist


def make_xlsx(path: Path, rows: list[tuple], period="（期間：令和8年1月1日～令和8年1月31日）", cached=True,
              furigana=False, inline=()) -> Path:
    """rows: (A, B, C)。C が "=…" なら式（cached のとき結果の値も入れる。値は rows の4番目）"""
    strings: list[str] = []

    def s(x):
        if x not in strings:
            strings.append(x)
        return strings.index(x)

    def cell(ref, v, res=None):
        if v is None:
            return ""
        if isinstance(v, str) and v.startswith("="):
            vv = f"<v>{res}</v>" if cached and res is not None else ""
            return f'<c r="{ref}"><f>{v[1:]}</f>{vv}</c>'
        if isinstance(v, str) and v in inline:
            return f'<c r="{ref}" t="inlineStr"><is><t>{v}</t></is></c>'
        if isinstance(v, str):
            return f'<c r="{ref}" t="s"><v>{s(v)}</v></c>'
        return f'<c r="{ref}"><v>{v}</v></c>'

    xml_rows = [f'<row r="1">{cell("A1", "月次損益計算書")}</row>',
                f'<row r="3">{cell("A3", "株式会社テスト")}{cell("C3", period)}</row>',
                f'<row r="4">{cell("A4", "勘定科目")}{cell("C4", "金額")}</row>']
    for i, r in enumerate(rows, start=5):
        a, b, c = r[:3]
        res = r[3] if len(r) > 3 else None
        xml_rows.append(f'<row r="{i}">{cell(f"A{i}", a)}{cell(f"B{i}", b)}{cell(f"C{i}", c, res)}</row>')
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rns = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    sheet = f'<worksheet {ns}><sheetData>{"".join(xml_rows)}</sheetData></worksheet>'
    ruby = '<rPh sb="0" eb="2"><t>フリガナ</t></rPh><phoneticPr fontId="1"/>' if furigana else ""
    sst = f'<sst {ns}>' + "".join(f"<si><t>{x}</t>{ruby}</si>" for x in strings) + "</sst>"
    wb = f'<workbook {ns} {rns}><sheets><sheet name="月次損益計算書" sheetId="1" r:id="rId1"/></sheets></workbook>'
    rels = ('<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("xl/workbook.xml", wb)
        z.writestr("xl/_rels/workbook.xml.rels", rels)
        z.writestr("xl/worksheets/sheet1.xml", sheet)
        z.writestr("xl/sharedStrings.xml", sst)
    return path


# 2026-07 以降の形（SPICE なし。売上高・売上原価は1行）
SIMPLE = [
    ("売上高", "売上高（Bar null）", 1000),
    ("売上原価", "売上原価（Bar null）", 200),
    ("売上総利益", None, "=C5-C6", 800),
    ("販売費及び一般管理費", "地代家賃", 300),
    (None, "人件費(店長)", 100),
    (None, "人件費(バイト)", 50),
    (None, "広告宣伝費", 20),
    (None, "決済手数料", "=C5*2.5%", 25),
    (None, "販管費合計", "=SUM(C8:C12)", 495),
    ("営業利益", None, "=C7-C13", 305),
    ("配当金（出資百万円あたり）", None, "=IF(C14*4%>=20000,C14*4%,20000)", 20000),
]

# 〜2026-06 の形（SPICE あり。合計の行あり。決済手数料に小数）
SPLIT = [
    ("売上高", "売上高（Bar null）", 1000),
    (None, "売上高（SPICE DRINK by//nu）", 99),
    (None, "売上高合計", "=C5+C6", 1099),
    ("売上原価", "売上原価（Bar null）", 200),
    (None, "売上原価（SPICE DRINK by//nu）", 9),
    (None, "売上原価合計", "=C8+C9", 209),
    ("売上総利益", None, "=C7-C10", 890),
    ("販売費及び一般管理費", "地代家賃", 300),
    (None, "決済手数料", "=C7*2.5%", 27.475),
    (None, "販管費合計", "=SUM(C12:C13)", 327.475),
    ("営業利益", None, "=C11-C14", 562.525),
]


def test_parse_simple(tmp_path):
    st = hist.parse_statement(make_xlsx(tmp_path / "202607_月次損益計算書.xlsx", SIMPLE,
                                        period="（期間：令和8年7月1日～令和8年7月31日）"))
    assert st.month == "2026-07" and st.period == ("2026-07-01", "2026-07-31")
    assert [r["code"] for r in st.rows] == ["sales_null", "cogs_null", "gross", "rent", "labor_owner", "labor_staff", "ad",
                                            "fee", "sga_total", "operating", "dividend"]
    assert st.get("operating") == 305 and st.get("dividend") == 20000
    assert hist.check(st) == []
    recs = hist.records(st)
    assert recs[0]["record_id"] == "H-202607-sales_null" and recs[0]["name"] == "2026-07 売上高（Bar null）"
    assert recs[0]["period"] == "2026-07-01〜2026-07-31" and recs[0]["kind"] == "売上高" and recs[0]["order"] == 1
    assert all(r["status"] == "有効" and r["store"] == "" and hist.SOURCE_MARK in r["notes"] for r in recs)


def test_parse_split_keeps_decimals(tmp_path):
    st = hist.parse_statement(make_xlsx(tmp_path / "202601_x.xlsx", SPLIT))
    assert st.get("sales_total") == 1099 and st.get("fee") == 27.475 and st.get("operating") == 562.525
    kinds = {r["code"]: r["kind"] for r in st.rows}
    assert kinds["sales_spice"] == "売上高" and kinds["sales_total"] == "合計" and kinds["cogs_spice"] == "売上原価"
    assert hist.check(st) == []


def test_period_short_month(tmp_path):
    st = hist.parse_statement(make_xlsx(tmp_path / "202511_x.xlsx", SIMPLE,
                                        period="（期間：令和7年11月20日～令和7年11月30日）"))
    assert st.period == ("2025-11-20", "2025-11-30")
    assert hist.parse_period("令和元年5月1日～令和元年5月31日") == ("2019-05-01", "2019-05-31")
    assert hist.parse_period("期間なし") is None


def test_check_finds_mismatch(tmp_path):
    bad = [r if r[1] != "販管費合計" else (None, "販管費合計", "=SUM(C8:C12)", 999) for r in SIMPLE]
    st = hist.parse_statement(make_xlsx(tmp_path / "202607_x.xlsx", bad, period="（期間：令和8年7月1日～令和8年7月31日）"))
    probs = hist.check(st)
    assert any("販管費合計" in p for p in probs) and any("営業利益" in p for p in probs)


def test_unknown_item_and_bad_values_stop(tmp_path):
    with pytest.raises(ValueError, match="知らない科目"):
        hist.parse_statement(make_xlsx(tmp_path / "202601_a.xlsx", SIMPLE + [(None, "謎の費用", 5)]))
    with pytest.raises(ValueError, match="金額が読めません"):
        hist.parse_statement(make_xlsx(tmp_path / "202601_b.xlsx", SIMPLE, cached=False))
    with pytest.raises(ValueError, match="合いません"):
        hist.parse_statement(make_xlsx(tmp_path / "202602_c.xlsx", SIMPLE))   # 期間は 1月
    with pytest.raises(ValueError, match="年月"):
        hist.parse_statement(make_xlsx(tmp_path / "x.xlsx", SIMPLE))
    with pytest.raises(ValueError, match="2回"):
        hist.parse_statement(make_xlsx(tmp_path / "202601_d.xlsx", SIMPLE + [(None, "通信費", 1), (None, "通信費", 2)]))


def test_load_dir_orders_and_rejects_duplicates(tmp_path):
    make_xlsx(tmp_path / "202602_x.xlsx", SIMPLE, period="（期間：令和8年2月1日～令和8年2月28日）")
    make_xlsx(tmp_path / "202601_x.xlsx", SIMPLE)
    stmts, probs = hist.load_dir(tmp_path)
    assert [s.month for s in stmts] == ["2026-01", "2026-02"] and probs == []
    make_xlsx(tmp_path / "202601_y.xlsx", SIMPLE)
    with pytest.raises(ValueError, match="同じ月"):
        hist.load_dir(tmp_path)


class FakeHist:
    def __init__(self) -> None:
        self.tasks: dict[str, dict] = {}
        self.calls = 0

    def list_tasks(self):
        return [dict(t) for t in self.tasks.values()]

    def upsert(self, gid, name, values, notes, section):
        self.calls += 1
        gid = gid or f"g{len(self.tasks) + 1}"
        t = self.tasks.setdefault(gid, {"gid": gid})
        t.update(values, name=name, section=section)
        if notes is not None:
            t["notes"] = notes
        return gid


def test_sync_idempotent_and_excludes_only_imported_months(tmp_path):
    jan = hist.records(hist.parse_statement(make_xlsx(tmp_path / "202601_x.xlsx", SIMPLE)))
    feb = hist.records(hist.parse_statement(make_xlsx(tmp_path / "202602_x.xlsx", SIMPLE,
                                                      period="（期間：令和8年2月1日～令和8年2月28日）")))
    t = FakeHist()
    st = hist.sync(t, jan + feb, log_fn=lambda *_: None)
    assert st.created == len(jan) + len(feb) and st.updated == 0
    st = hist.sync(t, jan + feb, log_fn=lambda *_: None)
    assert st.unchanged == len(jan) + len(feb) and st.created == st.updated == st.excluded == 0
    # 手入力のタスク（写し元の印なし）
    t.tasks["manual"] = {"gid": "manual", "record_id": "H-202601-memo", "month": "2026-01", "notes": "", "status": "有効"}
    # 1月だけ、広告宣伝費の行が無い資料で取り込み直す → 1月の広告宣伝費だけ対象外。2月と手入力は触らない
    jan2 = [r for r in jan if r["item"] != "広告宣伝費"]
    jan2[0] = {**jan2[0], "amount": 1111}
    st = hist.sync(t, jan2, log_fn=lambda *_: None)
    assert (st.updated, st.excluded) == (1, 1)
    ex = [x for x in t.tasks.values() if x.get("status") == "対象外"]
    assert [x["record_id"] for x in ex] == ["H-202601-ad"] and ex[0]["section"] == "対象外"
    assert t.tasks["manual"]["status"] == "有効"
    # dry-run は書かない
    calls = t.calls
    hist.sync(t, jan, dry_run=True, log_fn=lambda *_: None)
    assert t.calls == calls


def test_sync_treats_float_noise_as_same(tmp_path):
    recs = hist.records(hist.parse_statement(make_xlsx(tmp_path / "202601_x.xlsx", SPLIT)))
    t = FakeHist()
    hist.sync(t, recs, log_fn=lambda *_: None)
    for x in t.tasks.values():   # Asana の数値は小数の桁で丸めて返ることがある
        if isinstance(x.get("amount"), float):
            x["amount"] = round(x["amount"], 3) + 1e-9
    assert hist.sync(t, recs, log_fn=lambda *_: None).unchanged == len(recs)


def test_spice_rows_are_another_store(tmp_path):
    recs = hist.records(hist.parse_statement(make_xlsx(tmp_path / "202601_x.xlsx", SPLIT)))
    store = {r["record_id"].split("-", 2)[2]: r["store"] for r in recs}
    assert store["sales_spice"] == store["cogs_spice"] == hist.SPICE_STORE
    assert store["sales_null"] == store["sales_total"] == store["operating"] == ""


def test_furigana_inline_strings_and_aliases(tmp_path):
    rows = [r if r[1] != "販管費合計" else (None, "販管費計", r[2], r[3]) for r in SIMPLE]
    rows.insert(8, (None, "その他", 0))   # 販管費の「その他」（0 円）
    rows = [r if r[2] != "=SUM(C8:C12)" else r for r in rows]
    st = hist.parse_statement(make_xlsx(tmp_path / "202607_x.xlsx", rows, period="（期間：令和8年7月1日～令和8年7月31日）",
                                        furigana=True, inline=("地代家賃",)))
    codes = [r["code"] for r in st.rows]
    assert "sga_total" in codes and "other" in codes and "rent" in codes, "ふりがなを読まず、別名・インライン文字も読む"
    assert hist.check(st) == []


def test_empty_string_cells_and_period_end(tmp_path):
    rows = SIMPLE[:3] + [(" ", "", None)] + SIMPLE[3:]   # 空白だけのセルは空のセルと同じ
    st = hist.parse_statement(make_xlsx(tmp_path / "202607_x.xlsx", rows, period="（期間：令和8年7月1日～令和8年7月31日）"))
    assert len(st.rows) == len(SIMPLE)
    with pytest.raises(ValueError, match="合いません"):
        hist.parse_statement(make_xlsx(tmp_path / "202607_y.xlsx", SIMPLE, period="（期間：令和8年7月1日～令和8年8月31日）"))


def test_amounts_are_rounded_to_three_decimals(tmp_path):
    rows = [r if r[1] != "決済手数料" else (None, "決済手数料", "=C5*2.5%", 25.123456) for r in SIMPLE]
    st = hist.parse_statement(make_xlsx(tmp_path / "202607_x.xlsx", rows, period="（期間：令和8年7月1日～令和8年7月31日）"))
    assert st.get("fee") == 25.123, "Asana の欄（小数3桁）と同じ値にして、取り込み直しで毎回更新にならないように"
