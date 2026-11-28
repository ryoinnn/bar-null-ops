"""出資者ポータル（月次損益計算書の閲覧ページ。docs/investor_portal.md）。

社内のポータル（Artifact）とは別のもの。URL（推測できない合言葉つき）を知っている人だけが見られる。
出資者に見せてよい数字だけを、月ごとに1つの JSON にして専用の非公開バケット（Cloud Storage）に置き、
Cloud Run の investor-portal（app_investor.py）がそれを読んで表示する。investor-portal はバケットを読むだけで、
Firestore・Asana・秘密情報には触れない。

| 誰が                      | 何をする                                                                        |
|--------------------------|--------------------------------------------------------------------------------|
| 毎日のジョブ（10:05）       | 10日以降に、start_month から前月までのまだ載せていない月（manual_months を除く）を、月次 PDF と同じ集計（investor_report.build）で作って置く。PDF が有効なら、PDF が発行済みで合計が同じ月だけ |
| 本人の手元（cli）           | 過去のシート（xlsx）の取り込み・ポータルのデータからの載せ直し（publish）・合言葉の作り直し・一覧 |

一度置いた月は、自動では書き換えない（出資者が見た数字が後から変わらないように）。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets as pysecrets
import zipfile
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote
from xml.etree import ElementTree

from . import investor_report as ir

log = logging.getLogger(__name__)

VERSION = "1.1.0"                       # 出資者ポータルの版（X.Y.Z。docs/investor_portal.md §1）。古い版は old/investor_portal.html/
# 表の下に出す注記（この月から後の、ポータルのデータの月に出す）。月次 PDF の注記（investor_report.footnotes）と同じ文言を使う
NOTES = ((ir.RENTAL_IN_SALES_FROM, ir.footnotes(ir.RENTAL_IN_SALES_FROM)[-1]),)
SCHEMA = 1                              # 月の JSON の形の版
MONTHS_PREFIX = "months/"               # months/YYYY-MM.json
ACCESS_OBJECT = "config/access.json"    # {"token_sha256": …}（合言葉そのものは置かない）
STATE = "investor_portal"               # Firestore: 「まだ作れません」の知らせの間引き（investor_portal/YYYY-MM）
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,64}$")

# 出資者に見せてよい項目（これ以外は JSON に入れない・表示しない）
SALES_LABEL, COGS_LABEL = "売上高", "売上原価"
SGA_LABELS = ir.SGA_ORDER                # 地代家賃 … 通信費・その他（シートと同じ名前）
DOC_KEYS = {"v", "month", "period", "company", "store", "sales", "cogs", "gross", "sga", "sga_total", "operating",
            "dividend_per_million", "source", "published"}
SOURCES = ("sheet", "portal")


# ---------- 月の JSON（見せてよい数字だけ） ----------

def _num(v, what: str) -> float:
    if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v) or abs(v) >= 1e11:
        raise ValueError(f"{what} が数ではありません")
    return v


def _clean(v: float) -> int | float:
    """整数なら int、端数があれば小数3桁まで（シートの決済手数料などの端数を残す）。"""
    d = Decimal(str(v)).quantize(Decimal("0.001"))
    return int(d) if d == d.to_integral_value() else float(d)


def make_doc(*, month: str, period: tuple[str, str], company: str, store: str, sales, cogs,
             sga: list[tuple[str, float]], dividend_per_million, source: str, published: str) -> dict:
    """月の JSON を作る。合計（売上総利益・販管費計・営業利益）はここで計算する（シートの表示と同じく、表示のときに円未満を四捨五入）。"""
    total = sum((Decimal(str(v)) for _, v in sga), Decimal(0))
    gross = Decimal(str(sales)) - Decimal(str(cogs))
    doc = {"v": SCHEMA, "month": month, "period": list(period), "company": company, "store": store,
           "sales": _clean(sales), "cogs": _clean(cogs), "gross": _clean(float(gross)),
           "sga": [[k, _clean(v)] for k, v in sga], "sga_total": _clean(float(total)),
           "operating": _clean(float(gross - total)),
           "dividend_per_million": None if dividend_per_million is None else _clean(dividend_per_million),
           "source": source, "published": published}
    return sanitize(doc)


def sanitize(doc) -> dict:
    """見せてよい形かを確かめ、見せてよい項目だけの新しい dict を返す。違えば ValueError（書く前と表示する前の両方で使う）。"""
    if not isinstance(doc, dict) or doc.get("v") != SCHEMA:
        raise ValueError("形の版が違います")
    extra = set(doc) - DOC_KEYS
    if extra:
        raise ValueError(f"見せない項目が入っています: {sorted(extra)}")
    month = doc.get("month")
    if not isinstance(month, str) or not MONTH_RE.match(month):
        raise ValueError("対象月が正しくありません")
    period = doc.get("period")
    if (not isinstance(period, list) or len(period) != 2
            or not all(isinstance(p, str) and re.match(r"^\d{4}-\d{2}-\d{2}$", p) for p in period)):
        raise ValueError("期間が正しくありません")
    a, b = (date.fromisoformat(p) for p in period)
    if a > b or a.strftime("%Y-%m") != month or b.strftime("%Y-%m") != month:
        raise ValueError("期間が対象月と合いません")
    for k in ("company", "store"):
        if not isinstance(doc.get(k), str) or not doc[k] or len(doc[k]) > 60:
            raise ValueError(f"{k} が正しくありません")
    sga = doc.get("sga")
    if not isinstance(sga, list) or not sga:
        raise ValueError("販管費がありません")
    seen, lines = set(), []
    for row in sga:
        if not isinstance(row, list) or len(row) != 2 or row[0] not in SGA_LABELS or row[0] in seen:
            # 金額はログに出さない（行の名前だけ）
            raise ValueError(f"販管費の行が正しくありません: {row[0] if isinstance(row, list) and row else '?'}")
        seen.add(row[0])
        lines.append([row[0], _num(row[1], row[0])])
    out = {k: _num(doc.get(k), k) for k in ("sales", "cogs", "gross", "sga_total", "operating")}
    total = sum(Decimal(str(v)) for _, v in lines)
    if (abs(Decimal(str(out["gross"])) - (Decimal(str(out["sales"])) - Decimal(str(out["cogs"])))) > Decimal("0.01")
            or abs(Decimal(str(out["sga_total"])) - total) > Decimal("0.01")
            or abs(Decimal(str(out["operating"])) - (Decimal(str(out["gross"])) - total)) > Decimal("0.01")):
        raise ValueError("合計が合いません")
    div = doc.get("dividend_per_million")
    if div is not None:
        _num(div, "配当金")
    if doc.get("source") not in SOURCES:
        raise ValueError("数字の元が正しくありません")
    pub = doc.get("published")
    if not isinstance(pub, str) or not re.match(r"^\d{4}-\d{2}-\d{2}$", pub):
        raise ValueError("公開日が正しくありません")
    return {"v": SCHEMA, "month": month, "period": list(period), "company": doc["company"], "store": doc["store"],
            **out, "sga": lines, "dividend_per_million": div, "source": doc["source"], "published": pub}


def from_statement(st: ir.Statement, *, company: str, store: str, dividend_per_million, published: date) -> dict:
    """ポータルのデータ（月次 PDF と同じ集計）から月の JSON を作る。"""
    a, b = ir.month_bounds(st.month)
    return make_doc(month=st.month, period=(a.isoformat(), b.isoformat()), company=company, store=store,
                    sales=st.sales, cogs=st.cogs, sga=list(st.sga_lines), dividend_per_million=dividend_per_million,
                    source="portal", published=published.isoformat())


# ---------- 過去のシート（xlsx）の取り込み ----------
# 外部のライブラリを使わずに読む（xlsx は XML を zip にしたもの）。値は計算済みの値（Excel・スプレッドシートが保存した値）。

_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
       "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
       "pr": "http://schemas.openxmlformats.org/package/2006/relationships"}
MAX_XLSX = 5_000_000


def _text(node) -> str:
    """文字列の要素（si・is）の文字だけ。ふりがな（rPh）は読まない（Excel は日本語にふりがなを付けて保存することがある）。"""
    return "".join(t.text or "" for t in [*node.findall("m:t", _NS), *node.findall("m:r/m:t", _NS)])


def read_xlsx(path: Path) -> dict[str, object]:
    """最初のシートのセルを {"A1": 値} で返す（文字列か数）。"""
    if path.stat().st_size > MAX_XLSX:
        raise ValueError(f"{path.name}: ファイルが大きすぎます")
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            for si in ElementTree.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", _NS):
                shared.append(_text(si))
        wb = ElementTree.fromstring(z.read("xl/workbook.xml"))
        first = wb.find("m:sheets/m:sheet", _NS)
        rid = first.get(f"{{{_NS['r']}}}id") if first is not None else None
        target = "worksheets/sheet1.xml"
        if rid and "xl/_rels/workbook.xml.rels" in names:
            for rel in ElementTree.fromstring(z.read("xl/_rels/workbook.xml.rels")).findall("pr:Relationship", _NS):
                if rel.get("Id") == rid:
                    target = rel.get("Target", target).lstrip("/")
                    target = target[3:] if target.startswith("xl/") else target
        sheet = ElementTree.fromstring(z.read("xl/" + target))
    cells: dict[str, object] = {}
    for c in sheet.iter(f"{{{_NS['m']}}}c"):
        ref, typ = c.get("r"), c.get("t")
        v = c.find("m:v", _NS)
        if typ == "inlineStr":
            node = c.find("m:is", _NS)
            val = _text(node) if node is not None else ""
        elif v is None or v.text is None:
            continue
        elif typ == "s":
            val = shared[int(v.text)]
        elif typ in ("str", "e"):
            val = v.text
        elif typ == "b":
            val = v.text == "1"
        else:
            val = float(v.text)
            val = int(val) if val.is_integer() else val
        if ref and val not in ("", None):
            cells[ref] = val
    return cells


def _norm(s) -> str:
    """表記の揺れ（全角・半角の括弧、空白）を除いて比べる。"""
    return re.sub(r"\s", "", str(s or "")).replace("（", "(").replace("）", ")")


_SGA_NORM = {_norm(k): k for k in SGA_LABELS}
_ERA = re.compile(r"令和(\d+)年(\d+)月(\d+)日")


def parse_sheet(cells: dict[str, object], month: str, *, store: str = "Bar null") -> tuple[dict, list[str]]:
    """出資者向けシート（月次損益計算書）の値を読む。対象は store の行だけ（ほかの店の行は除き、合計を計算し直す）。
    返り値: (make_doc に渡す値, 補足の一覧)。形が想定と違えば ValueError。"""
    rows: dict[int, dict[str, object]] = {}
    for ref, v in cells.items():
        m = re.match(r"^([A-Z]+)(\d+)$", ref)
        if m:
            rows.setdefault(int(m.group(2)), {})[m.group(1)] = v
    notes: list[str] = []
    company = period = None
    sales = cogs = dividend = None
    other_sales = other_cogs = 0.0
    sheet_gross = sheet_sga_total = None
    sga: list[tuple[str, float]] = []
    in_sga = False
    for r in sorted(rows):
        a, b, c = rows[r].get("A"), rows[r].get("B"), rows[r].get("C")
        na, nb = _norm(a), _norm(b)
        if r == 3:
            company = str(a or "").strip() or None
            ds = _ERA.findall(str(c or ""))
            if len(ds) == 2:
                period = tuple(date(2018 + int(y), int(mo), int(d)).isoformat() for y, mo, d in ds)
            continue
        if na == "販売費及び一般管理費":
            in_sga = True
        if nb in (_norm(f"売上高({store})"),):
            sales = c
        elif nb.startswith("売上高(") and nb.endswith(")"):
            other_sales += float(c or 0)
            notes.append(f"{b} の行は除きました")
        elif nb in (_norm(f"売上原価({store})"),):
            cogs = c
        elif nb.startswith("売上原価(") and nb.endswith(")"):
            other_cogs += float(c or 0)
            notes.append(f"{b} の行は除きました")
        elif nb in ("売上高合計", "売上原価合計"):
            pass
        elif na == "売上総利益":
            sheet_gross = c
        elif nb in ("販管費計", "販管費合計"):
            sheet_sga_total = c
            in_sga = False
        elif in_sga and nb:
            label = _SGA_NORM.get(nb)
            if label is None:
                raise ValueError(f"販管費の行「{b}」は出資者ポータルの項目にありません")
            if not isinstance(c, int | float):
                raise ValueError(f"販管費の行「{b}」の金額がありません")
            sga.append((label, c))
        elif na.startswith("配当金"):
            dividend = c
    if not company or not period:
        raise ValueError("会社名・期間（3行目）が読めません")
    if not (period[0][:7] == month == period[1][:7]):
        raise ValueError(f"期間 {period} が対象月 {month} と合いません")
    if not isinstance(sales, int | float) or not isinstance(cogs, int | float):
        raise ValueError(f"売上高（{store}）・売上原価（{store}）の行が読めません")
    if not sga:
        raise ValueError("販管費の行が読めません")
    # シートの合計と突き合わせる（読み違いに気づくため）。合計の値が無い（数式の値が保存されていない）シートは取り込まない
    if not isinstance(sheet_sga_total, int | float) or not isinstance(sheet_gross, int | float):
        raise ValueError("シートの販管費計・売上総利益の値が読めません（保存し直したファイルで取り込んでください）")
    sga_sum = sum(Decimal(str(v)) for _, v in sga)
    if abs(Decimal(str(sheet_sga_total)) - sga_sum) > Decimal("0.01"):
        raise ValueError(f"販管費の合計がシートの販管費計と合いません（{float(sga_sum)} と {sheet_sga_total}）")
    want = Decimal(str(sales)) + Decimal(str(other_sales)) - Decimal(str(cogs)) - Decimal(str(other_cogs))
    if abs(Decimal(str(sheet_gross)) - want) > Decimal("0.01"):
        raise ValueError(f"売上総利益がシートと合いません（{float(want)} と {sheet_gross}）")
    if dividend is not None and not isinstance(dividend, int | float):
        raise ValueError("配当金の金額が読めません")
    return {"month": month, "period": period, "company": company, "sales": sales, "cogs": cogs, "sga": sga,
            "dividend_per_million": dividend}, notes


def sheet_month(path: Path) -> str | None:
    """ファイル名の頭の YYYYMM（例 202511_月次損益計算書.xlsx）から対象月を出す。"""
    m = re.match(r"^(\d{4})(\d{2})_", path.name)
    return f"{m.group(1)}-{m.group(2)}" if m and MONTH_RE.match(f"{m.group(1)}-{m.group(2)}") else None


# ---------- バケット（Cloud Storage の JSON API） ----------

class Bucket:
    """専用の非公開バケット。token_fn はアクセストークンを返す関数（呼ぶたびに取り直す）。"""

    API = "https://storage.googleapis.com/storage/v1/b"
    UPLOAD = "https://storage.googleapis.com/upload/storage/v1/b"

    def __init__(self, name: str, token_fn, *, attempts: int = 4, timeout: float = 10) -> None:
        """attempts・timeout: 読み取りのやり直しの回数と待ち時間（画面のサービスは短くして、失敗を長く待たせない）。"""
        if not re.match(r"^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$", name or ""):
            raise ValueError("バケットの名前が正しくありません")
        self.name, self.token_fn, self.attempts, self.timeout = name, token_fn, attempts, timeout

    def _h(self) -> dict:
        return {"Authorization": f"Bearer {self.token_fn()}"}

    def get(self, obj: str) -> bytes | None:
        from .http import request

        r = request("Cloud Storage", "GET", f"{self.API}/{self.name}/o/{quote(obj, safe='')}", headers=self._h(),
                    params={"alt": "media"}, allow=(404,), timeout=self.timeout, attempts=self.attempts)
        return None if r.status_code == 404 else r.content

    def put(self, obj: str, data: bytes, *, only_new: bool) -> bool:
        """書く。only_new なら、すでにあるときは書かずに False（上書きしない）。"""
        from .http import request

        params = {"uploadType": "media", "name": obj}
        if only_new:
            params["ifGenerationMatch"] = "0"
        r = request("Cloud Storage", "POST", f"{self.UPLOAD}/{self.name}/o", idempotent=False, timeout=30,
                    headers={**self._h(), "Content-Type": "application/json; charset=utf-8",
                             "Cache-Control": "no-store"},
                    params=params, content=data, allow=(412, 403) if only_new else ())
        if r.status_code == 412:
            return False
        if r.status_code == 403:
            # 消す権限の無いアカウント（sales-worker）が、すでにある名前に書こうとしたときは 403 になることがある。
            # 読み直して、あれば「すでにある」、無ければ本当に権限が無い
            if self.get(obj) is not None:
                return False
            from .http import ExternalAPIError

            raise ExternalAPIError("Cloud Storage", "POST upload", 403, r.text[:300])
        return True

    def list(self, prefix: str) -> list[str]:
        from .http import request

        out, token = [], None
        for _ in range(50):
            params = {"prefix": prefix, "fields": "items(name),nextPageToken", "maxResults": "1000"}
            if token:
                params["pageToken"] = token
            r = request("Cloud Storage", "GET", f"{self.API}/{self.name}/o", headers=self._h(), params=params,
                        timeout=self.timeout, attempts=self.attempts).json()
            out += [i["name"] for i in r.get("items") or []]
            token = r.get("nextPageToken")
            if not token:
                break
        return out


def token_fn():
    """Cloud Run ではサービスアカウントのトークン、手元では gcloud のログイン（本人）のトークン。"""
    if os.environ.get("K_SERVICE"):
        from .http import gcp_token

        return gcp_token
    import shutil
    import subprocess

    exe = os.environ.get("GCLOUD") or shutil.which("gcloud.cmd") or shutil.which("gcloud") or str(
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Cloud SDK" / "google-cloud-sdk" / "bin" / "gcloud.cmd")

    def fn() -> str:
        r = subprocess.run([exe, "auth", "print-access-token"], capture_output=True, text=True, encoding="utf-8")
        if r.returncode != 0 or not r.stdout.strip():
            raise RuntimeError("gcloud のログインが切れています。`gcloud.cmd auth login` でログインし直してください")
        return r.stdout.strip()

    return fn


def month_object(month: str) -> str:
    if not MONTH_RE.match(month):
        raise ValueError("対象月が正しくありません")
    return f"{MONTHS_PREFIX}{month}.json"


def write_month(bucket: Bucket, doc: dict, *, force: bool = False) -> bool:
    """月の JSON を置く。force でなければ、すでにある月は書き換えない（False を返す）。"""
    doc = sanitize(doc)
    data = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode()
    return bucket.put(month_object(doc["month"]), data, only_new=not force)


def read_months(bucket: Bucket) -> list[dict]:
    """置いてある月をすべて読む（形の違うものは表示しない）。古い順。"""
    out = []
    for name in bucket.list(MONTHS_PREFIX):
        m = re.match(rf"^{MONTHS_PREFIX}(\d{{4}}-\d{{2}})\.json$", name)
        if not m:
            continue
        raw = bucket.get(name)
        try:
            doc = sanitize(json.loads(raw or b"null"))
            if doc["month"] != m.group(1):
                raise ValueError("ファイル名と対象月が違います")
            out.append(doc)
        except (ValueError, TypeError, json.JSONDecodeError) as e:
            log.error("出資者ポータルの月のデータを表示できない: %s（%s）", name, e)
    return sorted(out, key=lambda d: d["month"])


# ---------- 合言葉（URL の一部） ----------

def new_token() -> str:
    return pysecrets.token_urlsafe(24)   # 32 文字（192 ビット）


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def access_doc(token: str, now: datetime) -> dict:
    return {"token_sha256": token_hash(token), "issued_at": now.isoformat(timespec="seconds")}


def token_ok(token: str, access: dict | None) -> bool:
    """URL の合言葉が正しいか（時間で中身が分からないように比べる）。"""
    want = (access or {}).get("token_sha256")
    if not isinstance(want, str) or len(want) != 64 or not isinstance(token, str) or not TOKEN_RE.match(token):
        return False
    return hmac.compare_digest(token_hash(token), want)


# ---------- 毎日のジョブのステップ ----------

def make_bucket(deps) -> Bucket:
    return Bucket(deps.settings.investor_portal.bucket, token_fn())


def months_between(first: str, last: str) -> list[str]:
    out, m = [], first
    while m <= last:
        out.append(m)
        y, mo = map(int, m.split("-"))
        m = f"{y + mo // 12:04d}-{mo % 12 + 1:02d}"
    return out


TOTAL_KEYS = ("sales", "cogs", "gross", "sga", "operating")


def step(deps, now: datetime | None = None, loader=None, bucket: Bucket | None = None) -> str:
    """start_month から前月までで、まだ載せていない月を、ポータルのデータから作って置く（10日以降）。
    manual_months の月は自動では載せない（最終の数字が決まってから本人の手順で載せる）。
    月次 PDF が有効なら、その月の PDF が発行済みで、合計が PDF と同じときだけ載せる（出資者が見る数字を PDF とそろえる）。
    戻り値はログ用の短い説明（金額は出さない）。"""
    from . import health

    s = deps.settings
    cfg = s.investor_portal
    if not cfg.enabled or not cfg.bucket:
        return "skipped"
    if s.dry_run:   # テスト用の Asana の数字を、出資者が見るバケットに入れない
        return "skipped-dry-run"
    now = now or datetime.now(s.tz)
    today = now.astimezone(s.tz).date()
    if today.day < cfg.issue_day:
        return "not-yet"
    last_month = ir.prev_month(today)
    if last_month < cfg.start_month:
        return "before-start"
    bucket = bucket or make_bucket(deps)
    have = set(bucket.list(MONTHS_PREFIX))
    todo = [m for m in months_between(cfg.start_month, last_month)
            if month_object(m) not in have and m not in cfg.manual_months]
    if not todo:
        return "nothing-to-do"   # 載せる月が無い（すべて載せ済み、または手で載せる月だけ）
    if loader is None:
        from .asana import AsanaAPI
        from .config import secret

        api = AsanaAPI(secret("ASANA_PAT"))
        loader = lambda: ir.load(api, s.asana_ids, s.asana_env)   # noqa: E731
    src = loader()
    pdf_on = s.investor_report.enabled and bool(s.investor_report.drive_folder_id)
    results = []
    for month in todo:
        st = ir.build(src, month, today)
        label = ir._month_label(month)
        pdf_state = deps.store.get_doc(ir.COLLECTION, month) or {}
        problems = list(st.problems)
        issued = pdf_state.get("status") == "issued"
        if pdf_on and not problems:
            if not issued and month == last_month:
                results.append("waiting-pdf")      # 前月分の PDF の発行を待つ（PDF のステップが発行・知らせる）
                continue
            if not issued:
                # 前月より前の月は、PDF のステップが扱わない（前月分だけ）ので、ここで知らせる
                problems.append("この月の月次 PDF が発行されていません（毎日の PDF の発行は前月分だけ）。"
                                "PDF を手元で作って確かめてから、手元の publish で載せてください")
            elif any((pdf_state.get("totals") or {}).get(k) != st.totals()[k] for k in TOTAL_KEYS):
                problems.append("発行済みの月次 PDF と合計が違います（PDF の発行のあとにデータが変わった）。"
                                "PDF を確かめてから、手元の publish で載せてください")
        if problems:
            # 月次 PDF のステップが同じ理由を知らせるとき（有効・前月・まだ発行されていない）は、ここでは知らせない
            pdf_notifies = pdf_on and month == last_month and not issued
            if not pdf_notifies:
                key = " / ".join(problems)
                state = deps.store.get_doc(STATE, month) or {}
                last = state.get("notified_on")
                if (state.get("problems") != key or not last
                        or (today - date.fromisoformat(last)).days >= cfg.renotify_days):
                    health.post(deps, f"【出資者ポータル】{label}分をまだ載せられません。"
                                      "直れば次の毎日のジョブ（10:05）でもう一度試します。\n"
                                + "\n".join(f"・{p}" for p in problems) + "\n手順: runbook「出資者ポータル」")
                    deps.store.set_doc(STATE, month, {"problems": key, "notified_on": today.isoformat()})
            results.append("waiting")
            continue
        doc = from_statement(st, company=s.investor_report.company, store=s.store_name,
                             dividend_per_million=cfg.dividend_per_million, published=today)
        if not write_month(bucket, doc):
            results.append("published")
            continue
        notes = "".join(f"\n・{n}" for n in st.notes)
        health.post(deps, f"【出資者ポータル】{label}分の月次損益計算書を載せました（ポータルのデータから）。{notes}")
        results.append("published-now")
    return ",".join(dict.fromkeys(results))
