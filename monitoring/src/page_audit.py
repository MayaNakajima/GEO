"""
ページの読み取り（試行）：GoogleのAIによく表示される当社ページに、推される理由が書かれているか
────────────────────────────────────────────────────────────────────
1) GSC「生成AI機能」のファイル（config/judge.json の page_audit.gsc_dir）から、
   サイトごとに表示回数の多い当社ページを top_n 件選ぶ
2) ページを読み込み、本文（ヘッダー・メニュー・フッターなどを除く）を取り出す
3) 判定AI（answer_judge と同じ設定）にページを読ませ、推される理由の観点
   （competitors.json の attributes）ごとに「具体的に書いてある／少し触れている／書いていない」と根拠を判定
4) 回答の読み取り判定（judge_*.json）で分かった「競合は推されるのに当社は語られていない理由」と並べ、
   data/page_audit_report.html と data/reports/page_audit_<YYYYMMDD>.json に出す

ページ本文は data/page_audit/pages.json、判定は data/page_audit/judgments.jsonl に保存し、
本文が変わっていないページは再判定しない。

使い方（monitoring フォルダで）:
    python src/page_audit.py --dry-run     # 判定せず、対象ページと新たに判定する件数だけ表示
    python src/page_audit.py --limit 3     # 新たに判定するのは3件まで（お試し）
    python src/page_audit.py --open        # 実行してレポートを開く
定期実行：config/judge.json の page_audit.enabled が true なら、回答の読み取り判定のあとに実行される。
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from html import escape
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import answer_judge  # noqa: E402  （設定・判定AIの呼び方・保存先を共用）
import insight_report  # noqa: E402

DATA_DIR = answer_judge.DATA_DIR
REPORTS_DIR = answer_judge.REPORTS_DIR
AUDIT_DIR = DATA_DIR / "page_audit"
PAGES_PATH = AUDIT_DIR / "pages.json"
JUDGE_PATH = AUDIT_DIR / "judgments.jsonl"

PROMPT_VERSION = "1"
LV_FULL, LV_PART, LV_NONE = "具体的に書いてある", "少し触れている", "書いていない"
LEVELS = [LV_FULL, LV_PART, LV_NONE]
MAX_CHARS = 40000  # これを超える本文は先頭だけを判定（truncated で記録）
USER_AGENT = "Mozilla/5.0 (compatible; GEO-page-audit; onward-cd internal)"
REMOVE_TAGS = ["script", "style", "noscript", "header", "nav", "footer", "aside", "form", "iframe", "svg"]

SITE_LABELS = {"CO": "コーポレート", "UN": "ユニフォーム", "SCH": "スクール",
               "MED": "メディカル（病院向け）", "MED-EC": "メディカル（EC）", "IS": "インサイトセールス"}


def pa_cfg(cfg: dict) -> dict:
    c = dict(cfg.get("page_audit") or {})
    c.setdefault("enabled", False)
    c.setdefault("gsc_dir", "")
    c.setdefault("top_n", 10)
    c.setdefault("max_age_days", 25)
    return c


# ================================================================== #
# 1) GSC 生成AI機能のページ
# ================================================================== #
def _read_sheet(path: str, name: str) -> list:
    import warnings
    warnings.filterwarnings("ignore", message="Workbook contains no default style")
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        if name not in wb.sheetnames:
            return []
        return [list(r) for r in wb[name].iter_rows(values_only=True)]
    finally:
        wb.close()


def load_ai_pages(gsc_dir: str, top_n: int) -> tuple:
    """サイトごとに最新の「生成AI機能」ファイルを選び、表示回数の多いページを返す。"""
    latest = {}
    for fp in glob.glob(os.path.join(gsc_dir, "*｜GSC｜Performance-on-Search-Generative-AI-Features*.xlsx")):
        site = os.path.basename(fp).split("｜")[0]
        if site not in latest or os.path.getmtime(fp) > os.path.getmtime(latest[site]):
            latest[site] = fp
    pages, files = [], []
    for site, fp in sorted(latest.items()):
        period = ""
        for r in _read_sheet(fp, "フィルタ"):
            if r and r[0] == "日付" and len(r) > 1:
                period = str(r[1])
        rows = _read_sheet(fp, "ページ")[1:]
        top = sorted([(str(r[0]), float(r[1] or 0)) for r in rows if r and r[0]], key=lambda x: -x[1])[:top_n]
        files.append({"site": site, "file": os.path.basename(fp), "period": period})
        pages += [{"site": site, "url": u, "imp": int(n)} for u, n in top]
    pages.sort(key=lambda p: -p["imp"])
    return pages, files


# ================================================================== #
# 2) ページ本文
# ================================================================== #
def fetch_text(url: str, timeout: int = 20) -> tuple:
    import requests
    from bs4 import BeautifulSoup
    r = requests.get(url, timeout=timeout, headers={"User-Agent": USER_AGENT})
    r.raise_for_status()
    if not r.encoding or r.encoding.lower() == "iso-8859-1":
        r.encoding = r.apparent_encoding
    soup = BeautifulSoup(r.text, "html.parser")
    title = soup.title.get_text(strip=True) if soup.title else ""
    for t in soup(REMOVE_TAGS):
        t.decompose()
    body = soup.find("main") or soup.find("article") or soup.body or soup
    return title, " ".join(body.get_text(" ").split())


def load_pages(pages: list, max_age_days: int, log=print) -> dict:
    """本文を取得（max_age_days 以内に取得済みなら保存分を使う）。戻り値: {url: {title, text, fetched_at, error?}}"""
    try:
        store = json.loads(PAGES_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        store = {}
    limit = datetime.now() - timedelta(days=max_age_days)
    fetched = errors = 0
    for p in pages:
        c = store.get(p["url"])
        if c and not c.get("error"):
            try:
                if datetime.strptime(c["fetched_at"], "%Y-%m-%d %H:%M:%S") >= limit:
                    continue
            except (KeyError, ValueError):
                pass
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            title, text = fetch_text(p["url"])
            store[p["url"]] = {"fetched_at": now, "title": title, "text": text}
            fetched += 1
        except Exception as e:
            store[p["url"]] = {"fetched_at": now, "error": str(e)[:200]}
            errors += 1
        time.sleep(1.0)
    if fetched or errors:
        AUDIT_DIR.mkdir(parents=True, exist_ok=True)
        PAGES_PATH.write_text(json.dumps(store, ensure_ascii=False, indent=1), encoding="utf-8")
    log(f"[page] ページ本文：取得 {fetched}件・失敗 {errors}件・保存分 {len(pages) - fetched - errors}件")
    return store


# ================================================================== #
# 3) 判定AI
# ================================================================== #
SYSTEM_PROMPT = (
    "あなたは、企業サイトのページを読み、そのページに何が具体的に書かれているかを分類する分析者です。"
    "ページに書かれていることだけをもとに判定し、推測で補ってはいけません。"
)


def _prompt(page: dict, text: str, categories: dict) -> str:
    cat_lines = "\n".join(f"- {k}（例: {'、'.join(v[:6])}）" for k, v in categories.items())
    return f"""次の当社サイトのページ本文を読み、生成AIがこの会社を「推す理由」になり得る観点ごとに、ページにどこまで書かれているかを判定してください。

## 観点
{cat_lines}

## 判定のしかた（観点ごと）
- {LV_FULL}: その観点について、数値・規格名・体制・具体的な事例・対象業種など、第三者が根拠として引用できる具体的な記述がある
- {LV_PART}: 言葉としては出てくるが、具体的な中身（数値・名前・体制など）がない
- {LV_NONE}: その観点の記述がない
evidence には判定の根拠となる本文の短い抜粋（60字以内）を入れてください。{LV_NONE} の場合は空文字にしてください。
summary には、このページが何について書かれたページかを40字以内で書いてください。

## ページ
URL: {page['url']}
タイトル: {page.get('title', '')}

## 本文
{text}
"""


def _schema(categories: dict) -> dict:
    return {
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "aspects": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "aspect": {"type": "string", "enum": list(categories)},
                        "level": {"type": "string", "enum": LEVELS},
                        "evidence": {"type": "string"},
                    },
                    "required": ["aspect", "level", "evidence"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["summary", "aspects"],
        "additionalProperties": False,
    }


class PageJudge:

    def __init__(self, cfg: dict, categories: dict):
        self.cfg, self.categories = cfg, categories
        self.schema = _schema(categories)
        self._client = None
        self._lock = threading.Lock()
        self.cache = {}
        if JUDGE_PATH.exists():
            for line in JUDGE_PATH.read_text(encoding="utf-8").splitlines():
                try:
                    d = json.loads(line)
                    self.cache[d["key"]] = d
                except Exception:
                    pass

    def key(self, url: str, text: str) -> str:
        src = "\x1f".join([PROMPT_VERSION, self.cfg["model"], url, text[:MAX_CHARS]])
        return hashlib.sha1(src.encode("utf-8")).hexdigest()

    def judge(self, page: dict, text: str) -> dict:
        k = self.key(page["url"], text)
        if k in self.cache:
            return self.cache[k]
        import anthropic
        if self._client is None:
            self._client = anthropic.Anthropic()
        kwargs = dict(
            model=self.cfg["model"], max_tokens=self.cfg["max_tokens"], system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": _prompt(page, text[:MAX_CHARS], self.categories)}],
            output_config={"effort": self.cfg["effort"],
                           "format": {"type": "json_schema", "schema": self.schema}},
        )
        if self.cfg.get("fallbacks"):
            resp = self._client.beta.messages.create(
                betas=["server-side-fallback-2026-07-01"], fallbacks=self.cfg["fallbacks"], **kwargs)
        else:
            resp = self._client.messages.create(**kwargs)
        if resp.stop_reason == "refusal":
            raise RuntimeError("判定AIが処理を断りました（refusal）")
        if resp.stop_reason == "max_tokens":
            raise RuntimeError("判定が max_tokens で打ち切られました")
        out = json.loads(next((b.text for b in resp.content if b.type == "text"), ""))
        rec = {"key": k, "url": page["url"], "judged_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
               "model": self.cfg["model"], "truncated": len(text) > MAX_CHARS, **out}
        with self._lock:
            self.cache[k] = rec
            AUDIT_DIR.mkdir(parents=True, exist_ok=True)
            with open(JUDGE_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec


# ================================================================== #
# 4) レポート
# ================================================================== #
def latest_judge_report() -> tuple:
    files = sorted(REPORTS_DIR.glob("judge_*.json"))
    if not files:
        return None, ""
    return json.loads(files[-1].read_text(encoding="utf-8")), files[-1].name


def gap_reasons(jrep: dict | None) -> list:
    """競合平均より当社が20pt以上低い理由（分析ダッシュボードの judgeGaps と同じ基準）。"""
    if not jrep:
        return []
    cols = (jrep.get("reasons") or {}).get("columns") or []
    if not cols or cols[0]["name"] != jrep.get("own_label") or len(cols) < 2:
        return []
    gaps = []
    for r in (jrep.get("reasons") or {}).get("rows") or []:
        v = r.get("values") or []
        own, cs = v[0] if v else 0, v[1:]
        avg = round(sum(cs) / len(cs), 1) if cs else 0
        if avg - own >= 20:
            gaps.append({"reason": r["reason"], "own": own, "avg": avg})
    return sorted(gaps, key=lambda g: -(g["avg"] - g["own"]))


def build_report(pages: list, store: dict, pj: PageJudge, files: list, jrep, jfile) -> dict:
    gaps = gap_reasons(jrep)
    gap_names = [g["reason"] for g in gaps]
    rows = []
    for p in pages:
        c = store.get(p["url"]) or {}
        row = dict(p, title=c.get("title", ""), chars=len(c.get("text", "")))
        if c.get("error"):
            row["error"] = c["error"]
        else:
            rec = pj.cache.get(pj.key(p["url"], c.get("text", "")))
            if rec:
                row["summary"] = rec.get("summary", "")
                row["aspects"] = {a["aspect"]: {"level": a["level"], "evidence": a["evidence"]}
                                  for a in rec.get("aspects", [])}
                row["truncated"] = rec.get("truncated", False)
            else:
                row["error"] = "未判定（エラーまたは件数制限）"
        rows.append(row)
    judged = [r for r in rows if "aspects" in r]
    per_gap = []
    for g in gap_names:
        lv = [r["aspects"].get(g, {}).get("level", LV_NONE) for r in judged]
        per_gap.append({"reason": g, **{L: lv.count(L) for L in LEVELS}})
    # 書き足す候補：理由の差の観点が「書いていない」ページを、表示回数の多い順に
    cands = []
    for r in judged:
        miss = [g for g in gap_names if r["aspects"].get(g, {}).get("level", LV_NONE) == LV_NONE]
        if miss:
            cands.append({"site": r["site"], "url": r["url"], "title": r["title"], "imp": r["imp"],
                          "summary": r.get("summary", ""), "missing": miss})
    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "model": pj.cfg["model"], "files": files, "judge_file": jfile,
        "gaps": gaps, "aspects": list(pj.categories), "per_gap": per_gap,
        "pages": rows, "candidates": cands[:15],
        "summary": {"pages": len(rows), "judged": len(judged)},
    }


def render_html(rep: dict, out: Path) -> Path:
    gaps = [g["reason"] for g in rep["gaps"]]
    cls = {LV_FULL: "ok", LV_PART: "mid", LV_NONE: "bad"}
    short = {LV_FULL: "具体的", LV_PART: "少し", LV_NONE: "なし"}
    gap_txt = "、".join(f"{g['reason']}（競合平均 {g['avg']}% ／ 当社 {g['own']}%）" for g in rep["gaps"]) \
        or "（回答の読み取り判定がないため、理由の差はまだ分かりません）"
    pg_rows = "".join(
        f"<tr><td>{escape(x['reason'])}</td>" + "".join(f"<td class='num'>{x[L]}</td>" for L in LEVELS) + "</tr>"
        for x in rep["per_gap"])
    cand_rows = "".join(
        f"<tr><td>{escape(SITE_LABELS.get(c['site'], c['site']))}</td>"
        f"<td><a href='{escape(c['url'])}' target='_blank'>{escape(c['title'] or c['url'])}</a>"
        f"<div class='muted'>{escape(c['summary'])}</div></td><td class='num'>{c['imp']:,}</td>"
        f"<td>{escape('、'.join(c['missing']))}</td></tr>" for c in rep["candidates"])
    head = "".join(f"<th>{escape(a)}</th>" for a in gaps) + "<th>ほかの観点で「具体的」</th>"
    page_rows = []
    for r in rep["pages"]:
        link = f"<a href='{escape(r['url'])}' target='_blank'>{escape(r['title'] or r['url'])}</a>"
        if "aspects" not in r:
            page_rows.append(f"<tr><td>{escape(SITE_LABELS.get(r['site'], r['site']))}</td><td>{link}</td>"
                             f"<td class='num'>{r['imp']:,}</td><td colspan='{len(gaps) + 1}' class='muted'>"
                             f"{escape(r.get('error', ''))}</td></tr>")
            continue
        cells = ""
        for a in gaps:
            v = r["aspects"].get(a, {"level": LV_NONE, "evidence": ""})
            cells += (f"<td class='{cls[v['level']]}'><b>{short[v['level']]}</b>"
                      + (f"<div class='ev'>{escape(v['evidence'])}</div>" if v["evidence"] else "") + "</td>")
        others = [a for a in rep["aspects"] if a not in gaps and r["aspects"].get(a, {}).get("level") == LV_FULL]
        page_rows.append(f"<tr><td>{escape(SITE_LABELS.get(r['site'], r['site']))}</td>"
                         f"<td>{link}<div class='muted'>{escape(r.get('summary', ''))}</div></td>"
                         f"<td class='num'>{r['imp']:,}</td>{cells}<td class='small'>{escape('、'.join(others)) or '－'}</td></tr>")
    files = "、".join(f"{SITE_LABELS.get(f['site'], f['site'])}（{f['period']}）" for f in rep["files"])
    s = rep["summary"]
    html = f"""<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>ページの読み取り（試行）</title>
<style>
:root{{--bg:#f7f8fa;--card:#fff;--ink:#1a2233;--muted:#6b7280;--line:#e5e7eb;--accent:#2563eb;}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);font-family:"Segoe UI","Meiryo",sans-serif;line-height:1.6}}
.wrap{{max-width:1180px;margin:0 auto;padding:28px 16px 60px}}h1{{font-size:22px;margin:0 0 4px}}
h2{{font-size:16px;margin:28px 0 10px;padding-left:10px;border-left:4px solid var(--accent)}}
.sub,.muted{{color:var(--muted);font-size:12px}}.card{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;overflow-x:auto}}
.note{{background:#fffaf0;border-left:4px solid #f59e0b;padding:10px 14px;font-size:14px;margin:12px 0}}
table{{width:100%;border-collapse:collapse;font-size:13px}}th,td{{text-align:left;padding:7px 8px;border-bottom:1px solid var(--line);vertical-align:top}}
th{{color:var(--muted);font-size:12px}}td.num{{text-align:right}}td.small{{font-size:12px}}
td.ok{{background:#ecfdf5}}td.mid{{background:#fffbeb}}td.bad{{background:#fef2f2}}.ev{{font-size:11px;color:#374151}}
</style></head><body><div class="wrap">
<h1>ページの読み取り（試行）— GoogleのAIによく表示される当社ページに、推される理由が書かれているか</h1>
<div class="sub">作成: {escape(rep['generated_at'])} ／ 判定AI: {escape(rep['model'])} ／ 対象: GSC 生成AI機能 {escape(files)} の各サイト上位ページ
（{s['judged']}/{s['pages']}ページ判定）／ 理由の差: {escape(rep['judge_file'] or 'なし')}</div>
<div class="note"><b>競合は推されているのに、当社は語られていない理由</b>（回答の読み取り判定より）：{escape(gap_txt)}<br>
この観点が、GoogleのAIによく表示される当社ページにどこまで書かれているかを、判定AIにページを読ませて確かめました。
「なし」のページが、書き足す先の候補です。</div>
<h2>① 観点ごとのページ数</h2>
<div class="card"><table><tr><th>観点</th>{''.join(f'<th>{L}</th>' for L in LEVELS)}</tr>{pg_rows}</table></div>
<h2>② 書き足す先の候補（表示回数の多い順）</h2>
<div class="card"><table><tr><th>サイト</th><th>ページ</th><th>AIでの表示回数</th><th>書いていない観点</th></tr>{cand_rows or '<tr><td colspan="4" class="muted">該当なし</td></tr>'}</table></div>
<h2>③ ページごとの判定</h2>
<div class="card"><table><tr><th>サイト</th><th>ページ</th><th>AIでの表示回数</th>{head}</tr>{''.join(page_rows)}</table>
<div class="muted">具体的＝数値・規格名・体制・事例・対象業種など、根拠として引用できる記述がある／少し＝言葉はあるが中身がない／なし＝記述がない。
本文はヘッダー・メニュー・フッターを除いたもの。判定はAIによるもので、読み違いがあり得ます。</div></div>
</div></body></html>"""
    out.write_text(html, encoding="utf-8")
    return out


# ================================================================== #
# 実行
# ================================================================== #
def run(cfg: dict | None = None, limit: int | None = None, dry_run: bool = False, log=print) -> dict | None:
    cfg = cfg or answer_judge.load_cfg()
    pc = pa_cfg(cfg)
    if not pc["gsc_dir"] or not os.path.isdir(pc["gsc_dir"]):
        log(f"[page] GSC のフォルダが見つかりません: {pc['gsc_dir'] or '（未設定）'}")
        return None
    pages, files = load_ai_pages(pc["gsc_dir"], int(pc["top_n"]))
    if not pages:
        log("[page] GSC 生成AI機能のページがありません")
        return None
    log(f"[page] 対象 {len(pages)}ページ（" + "、".join(f"{f['site']} {f['period']}" for f in files) + "）")
    categories = insight_report.load_competitors_cfg().get("attributes", {})
    pj = PageJudge(cfg, categories)
    if dry_run:
        try:
            store = json.loads(PAGES_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            store = {}
        known = sum(1 for p in pages if p["url"] in store and not store[p["url"]].get("error")
                    and pj.key(p["url"], store[p["url"]].get("text", "")) in pj.cache)
        log(f"[page] 新たに判定する見込み: {len(pages) - known}ページ（本文が変わっていれば再判定）")
        return None
    store = load_pages(pages, int(pc["max_age_days"]), log=log)
    todo = [p for p in pages if not store.get(p["url"], {}).get("error")
            and pj.key(p["url"], store[p["url"]]["text"]) not in pj.cache]
    if limit is not None:
        todo = todo[:limit]
    if todo:
        log(f"[page] 新たに判定: {len(todo)}ページ（モデル {cfg['model']}）")
    errors = 0
    with ThreadPoolExecutor(max_workers=max(1, int(cfg.get("workers", 4)))) as ex:
        futs = {ex.submit(pj.judge, dict(p, title=store[p["url"]].get("title", "")), store[p["url"]]["text"]): p
                for p in todo}
        for f in as_completed(futs):
            try:
                f.result()
            except Exception as e:
                errors += 1
                log(f"[page] 判定エラー（{futs[f]['url']}）: {e}")
    if errors:
        log(f"[page] エラー {errors}件（次回の実行で再判定します）")
    jrep, jfile = latest_judge_report()
    rep = build_report(pages, store, pj, files, jrep, jfile)
    render_html(rep, DATA_DIR / "page_audit_report.html")
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    (REPORTS_DIR / f"page_audit_{datetime.now():%Y%m%d}.json").write_text(
        json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"[page] レポート: data/page_audit_report.html（判定 {rep['summary']['judged']}/{rep['summary']['pages']}ページ）")
    return rep


def main(argv=None):
    ap = argparse.ArgumentParser(description="ページの読み取り（試行）")
    ap.add_argument("--limit", type=int, help="新たに判定するページ数の上限（お試し用）")
    ap.add_argument("--dry-run", action="store_true", help="判定せず、対象と件数だけ表示")
    ap.add_argument("--open", action="store_true", help="作成後にブラウザで開く")
    args = ap.parse_args(argv)
    rep = run(limit=args.limit, dry_run=args.dry_run)
    if rep and args.open:
        webbrowser.open((DATA_DIR / "page_audit_report.html").resolve().as_uri())
    return 0


if __name__ == "__main__":
    sys.exit(main())
