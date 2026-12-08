#!/usr/bin/env python3
"""Monitor source-backed 8-card GPU WHOLE-MACHINE monthly rental quotes.

IMPORTANT:
- No GPU-hour or single-card quotes are accepted.
- Never multiply an hourly rate by 8x720 to fabricate a monthly machine quote.
- Every reported number must be an explicitly published CNY/server/month value.
- Source dates and lease conditions are retained when published; undated supplier quotes are observed page prices, not confirmed availability.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen

BEIJING = timezone(timedelta(hours=8))
SOURCES = (
    "https://chinasuanli.com/prices/?billing=monthly",
)
SPECS = (
    ("4090D", 24), ("4090", 24), ("5090", 32), ("L20", 48),
    ("910B2", 64), ("PRO6000D", 84), ("PRO6000", 96),
    ("A100", 80), ("A800", 80), ("H100", 80),
    ("H20", 96), ("H20", 141), ("H200", 141), ("B300", 288),
)


class VisibleText(HTMLParser):
    BREAKS = {"article", "section", "div", "p", "br", "h1", "h2", "h3",
              "li", "td", "th", "tr"}
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.ignored = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self.ignored += 1
        elif not self.ignored and tag in self.BREAKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript"):
            self.ignored = max(0, self.ignored - 1)
        elif not self.ignored and tag in self.BREAKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.ignored and data.strip():
            self.parts.append(data)

    def lines(self):
        text = "".join(self.parts)
        return [re.sub(r"\s+", " ", s).strip() for s in text.splitlines() if s.strip()]


def fetch_html(url):
    req = Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; ai-news-radar/1.0; public-prices)",
        "Accept": "text/html,application/xhtml+xml",
    })
    with urlopen(req, timeout=25) as response:
        if response.status != 200:
            raise RuntimeError("Source returned HTTP " + str(response.status))
        raw = response.read(2_000_000)
        return raw.decode("utf-8", errors="replace")


def model_from_title(title):
    t = re.sub(r"\s+", "", title).upper()
    if "4090D" in t:
        name = "4090D"
    elif "4090" in t:
        name = "4090"
    elif "5090" in t:
        name = "5090"
    elif "L20" in t:
        name = "L20"
    elif "910B2" in t:
        name = "910B2"
    elif "910B" in t:
        return None  # Never label a generic 910B offer as specific 910B2.
    elif "PRO6000D" in t:
        name = "PRO6000D"
    elif "PRO6000" in t:
        name = "PRO6000"
    else:
        match = re.search(r"(H200|H100|H20|A100|A800|B300)", t)
        name = match.group(1) if match else None
    vram_match = re.search(r"(\d{2,3})\s*(?:GB|G)\b", title, re.I)
    vram = int(vram_match.group(1)) if vram_match else None
    return (name, vram) if (name, vram) in SPECS else None


def parse_dt(value):
    match = re.search(r"(\d{4})[./-](\d{2})[./-](\d{2})\s+(\d{2}):(\d{2})", value)
    if not match:
        return None
    return datetime(*(int(x) for x in match.groups()), tzinfo=BEIJING)


def parse_chinasuanli(html, now):
    parser = VisibleText()
    parser.feed(html)
    lines = parser.lines()
    rows = []
    monthly_indexes = [i for i, line in enumerate(lines) if "整机包月折算价" in line]
    for i in monthly_indexes:
        # Every monthly card must have its own published monthly fee and card count.
        stop = next((j for j in range(i + 1, min(i + 70, len(lines)))
                     if "采集：" in lines[j]), min(i + 70, len(lines)))
        block_lines = lines[i:stop + 1]
        block = " ".join(block_lines)

        title = next((s for s in block_lines[1:12]
                      if ("/" in s or "整机" in s or "服务器" in s)
                      and re.search(r"(RTX|4090|5090|A100|A800|H100|H20|H200|L20|B300|910B|PRO)", s, re.I)), "")
        model_spec = model_from_title(title)
        if not model_spec:
            continue
        if not (re.search(r"8\s*卡(?:整机|裸金属)", block, re.I) or
                re.search(r"单机卡数\s*8(?:\D|$)", block)):
            continue
        if not ("包月" in block or "元/月" in block):
            continue

        match = re.search(r"(?:官网整机挂牌价|整机活动价)\s*([\d,]+)\s*元\s*/\s*月", block)
        if not match:
            continue
        price = int(match.group(1).replace(",", ""))
        if not (500 <= price < 2_000_000):
            continue
        collected = re.search(r"采集[：:]\s*([\d./-]{10}\s+\d{2}:\d{2})", block)
        expiry = re.search(r"有效期至[：:]\s*([\d./-]{10}\s+\d{2}:\d{2})", block)
        as_of = parse_dt(collected.group(1)) if collected else None
        expires = parse_dt(expiry.group(1)) if expiry else None
        if not as_of or not expires or as_of > now or expires <= now:
            continue
        provider = block_lines[0].split("·")[0].strip()
        rows.append({
            "model": model_spec[0],
            "vram_gb": model_spec[1],
            "gpu_count": 8,
            "price_cny_server_month": price,
            "provider": provider,
            "pricing_type": "整机包月挂牌价（未经成交核验）",
            "rental_term": "页面标示包月；实际合同条款需核实",
            "collected_at": as_of.isoformat(),
            "expires_at": expires.isoformat(),
            "source_url": SOURCES[0],
            "original_title": title,
        })
    return rows, {"visible_lines": len(lines), "monthly_blocks": len(monthly_indexes)}


# Direct supplier pages: parse only explicit monthly prices for exactly eight GPUs.
JY_URL = "https://www.jygpu.com/"
JY_MONTH_URL = "https://www.jygpu.com/markets/bms?type=month"
YF_URL = "https://www.861.cn/suanli/"
# The CJK text after /月 may be adjacent in HTML; do not require a word boundary.
PRICE_RE = re.compile(r"[¥￥]\s*([\d,]+)\s*(?:元\s*)?(?:起\s*)?/\s*月")


def offer(spec, price, provider, url, title, now, term, kind):
    if spec not in SPECS or not 500 <= price < 2_000_000:
        return None
    return {
        "model": spec[0], "vram_gb": spec[1], "gpu_count": 8,
        "price_cny_server_month": price, "provider": provider,
        "pricing_type": kind, "rental_term": term,
        "collected_at": now.isoformat(), "expires_at": None,
        "source_url": url, "original_title": title,
    }


def parse_jygpu(html, now):
    parser = VisibleText()
    parser.feed(html)
    lines = parser.lines()
    rows = []
    title_re = re.compile(r"^(?:RTX\s*)?(?:4090D?|5090|H100|H200|A100|A800|H20|L20|910B2?|B300|PRO\s*6000D?)\s+\d{2,3}\s*G(?:B)?\s*[X×*]\s*8\s*裸金属服务器$", re.I)
    for i, title in enumerate(lines):
        if not title_re.fullmatch(title):
            continue
        spec = model_from_title(title)
        if not spec:
            continue
        # A card ends at its next action or another card title, never another offer.
        prices = []
        for line in lines[i + 1:i + 19]:
            if title_re.fullmatch(line) or "立即租用" in line or "联系算力顾问" in line:
                break
            if not re.fullmatch(r"\s*[¥￥]\s*[\d,]+\s*(?:元\s*)?/\s*月\s*", line):
                continue
            match = PRICE_RE.fullmatch(line)
            if match:
                prices.append(int(match.group(1).replace(",", "")))
        if prices:
            row = offer(spec, min(prices), "极智算", JY_URL, title, now,
                        "官网展示月价/活动价；优惠、库存及合同需确认",
                        "供应商官网展示价，未披露有效期")
            if row:
                rows.append(row)
    return rows, {"visible_lines": len(lines), "matched_cards": len(rows)}


class MonthlyCards(HTMLParser):
    """Collect named H3 offers separately; never borrow a neighbouring card's price."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cards = []
        self.heading = None
        self.current = None
        self.ignored = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self.ignored += 1
        elif not self.ignored and tag in ("h1", "h2", "h3"):
            self.current = None
            self.heading = [] if tag == "h3" else None

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript"):
            self.ignored = max(0, self.ignored - 1)
        elif not self.ignored and tag == "h3" and self.heading is not None:
            self.current = []
            self.cards.append((" ".join(self.heading), self.current))
            self.heading = None

    def handle_data(self, data):
        if self.ignored or not data.strip():
            return
        if self.heading is not None:
            self.heading.append(data.strip())
        elif self.current is not None:
            self.current.append(data.strip())


def parse_jygpu_h20_monthly(html, now):
    parser = MonthlyCards()
    parser.feed(html)
    rows = []
    for title, parts in parser.cards:
        title = re.sub(r"\s+", " ", title).strip()
        model = re.fullmatch(r"(?:NVIDIA\s+)?H20\s+(96|141)\s*G(?:B)?\s*[×x*]\s*8\s*裸金属服务器", title, re.I)
        if not model:
            continue
        # The public card ends at its own quote button, before subsequent detail panels.
        body = re.split(r"获取报价|立即支付|提交报价需求", " ".join(parts), maxsplit=1)[0]
        match = re.search(r"预估单价\s*[¥￥]\s*([\d,]+)\s*元\s*/\s*台\s*/\s*月\s*适用\s*[:：]\s*([^·]{1,30})\s*·\s*8\s*卡整机\s*·\s*整机月付", body)
        if not match or not re.search(r"8\s*卡\s*/\s*机", body):
            continue
        region = match.group(2).strip()
        row = offer(("H20", int(model.group(1))), int(match.group(1).replace(",", "")),
                    "极智算", JY_MONTH_URL, title, now,
                    region + "；8卡整机月付；库存、税费及合同需确认",
                    "供应商官网预估整机月价，未披露有效期")
        if row:
            rows.append(row)
    return rows, {"heading_cards": len(parser.cards), "matched_h20_cards": len(rows)}


class TableRows(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.row = None
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag in ("th", "td") and self.row is not None:
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("th", "td") and self.cell is not None and self.row is not None:
            self.row.append(re.sub(r"\s+", " ", " ".join(self.cell)).strip())
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None


def parse_yifang(html, now):
    parser = TableRows()
    parser.feed(html)
    rows = []
    correct_table = False
    for cells in parser.rows:
        if len(cells) != 6:
            correct_table = False
            continue
        if cells[0] == "系列":
            correct_table = (
                cells[1] == "卡数" and cells[2] == "显存" and
                cells[-1] in ("参考价/月", "参考价 / 月")
            )
            continue
        if not correct_table or not re.fullmatch(r"8\s*卡", cells[1]):
            continue
        spec = model_from_title(cells[0] + " " + cells[2])
        match = PRICE_RE.fullmatch(cells[-1])
        if not spec or not match:
            continue
        price = int(match.group(1).replace(",", ""))
        term = "整机参考月价；租期、库存、配置与正式报价需确认"
        if spec[0] == "5090":
            term = "长租参考价；闭口合同及押金条件以官网为准"
        row = offer(spec, price, "易方科贸", YF_URL, cells[0] + " " + cells[2],
                    now, term, "供应商官网参考价，未披露有效期")
        if row:
            rows.append(row)
    return rows, {"table_rows": len(parser.rows), "matched_rows": len(rows)}


def quote_key(q):
    return (q["model"], q["vram_gb"], q["provider"], q["source_url"], q["rental_term"])


def dedupe(rows):
    result = {}
    for q in rows:
        key = quote_key(q)
        if key not in result or q["price_cny_server_month"] < result[key]["price_cny_server_month"]:
            result[key] = q
    return sorted(result.values(), key=lambda q: (q["model"], q["vram_gb"], q["provider"], q["price_cny_server_month"]))


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def date_label(q):
    return (q["expires_at"][:10] if q.get("expires_at") else "未公布有效期")


def report_table(rows, now, statuses, previous):
    old = {quote_key(q): q for q in previous.get("quotes", [])}
    lines = [
        "# GPU 8 卡整机月租报价",
        "",
        "本次页面采集：" + now.strftime("%Y-%m-%d %H:%M 北京时间"),
        "口径：人民币/台/月；仅公开明确的 8 卡整机月价。非成交价，不保证库存。",
        "官网未公布报价有效期时，只记录本次观测日期，不伪造有效期。",
        "不同合同、配置、区域的报价不可直接等同；不将单卡/小时价折算。",
        "",
        "| 8 卡整机 | 月价 | 来源/类型 | 有效期 | 条件 | 同源上次价差 |",
        "|---|---:|---|---|---|---:|",
    ]
    for name, vram in SPECS:
        matches = [q for q in rows if (q["model"], q["vram_gb"]) == (name, vram)]
        if not matches:
            lines.append(f"| {name} {vram}GB×8 | 暂无本次有效观测 | - | - | - | - |")
        for q in matches:
            prior = old.get(quote_key(q))
            change = "-"
            if prior:
                before = prior["price_cny_server_month"]
                delta = q["price_cny_server_month"] - before
                change = f"{delta:+,} ({delta / before:+.1%})"
            lines.append(f'| {name} {vram}GB×8 | ¥{q["price_cny_server_month"]:,} '
                         f'| [{q["provider"]}]({q["source_url"]})·{q["pricing_type"]} '
                         f'| {date_label(q)} | {q["rental_term"]} | {change} |')
    lines += ["", "数据源状态："]
    lines += [f"- {s['name']}：{s['status']}（{s['count']} 条）" for s in statuses]
    if not rows and previous.get("quotes"):
        lines += ["", "上次成功采集：" + previous.get("generated_at", "未知"),
                  "历史观测仅供参考，不能视为当前价格："]
        lines += [f'- {q["model"]} {q["vram_gb"]}GB×8：¥{q["price_cny_server_month"]:,}/月（{q["provider"]}）'
                  for q in previous["quotes"]]
    return "\n".join(lines) + "\n"


def push_bark(config, title, message):
    accounts = [x.strip() for x in config.split(";") if x.strip()][:3]
    if not accounts:
        raise RuntimeError("BARK_URL missing")
    successes = 0
    for index, uri in enumerate(accounts, 1):
        try:
            parsed = urlparse(uri)
            parts = [part for part in parsed.path.split("/") if part]
            if parsed.scheme != "https" or not parsed.netloc or not parts:
                raise ValueError("Bark account URL invalid")
            body = {"title": title, "body": message, "group": "TrendRadar GPU整机月租",
                    "sound": "default", "action": "none", "device_key": parts[0]}
            req = Request(f"{parsed.scheme}://{parsed.netloc}/push",
                          data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                          headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
            with urlopen(req, timeout=30) as resp:
                ack = json.load(resp)
                if resp.status != 200 or not isinstance(ack, dict) or ack.get("code") != 200:
                    raise RuntimeError("Bark acknowledgement not 200")
            successes += 1
            print(f"Bark account {index}: accepted code=200")
        except Exception as exc:
            print(f"Bark account {index}: failed ({type(exc).__name__})", file=sys.stderr)
    print(f"Bark delivery accepted by {successes}/{len(accounts)} accounts.")
    if successes != len(accounts):
        raise RuntimeError("One or more Bark accounts failed; notification will be retried")


def main():
    now = datetime.now(BEIJING)
    output = Path(os.environ.get("GPU_WHOLE_OUTPUT", "output/gpu_whole_prices"))
    state_dir = output / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    state_path = state_dir / "notification.json"
    good_path = state_dir / "last_good.json"
    state = load_json(state_path, {})
    previous = load_json(good_path, {})
    rows, statuses = [], []
    for name, url, parse in (
        ("中国算力网", SOURCES[0], parse_chinasuanli),
        ("极智算", JY_URL, parse_jygpu),
        ("极智算H20整机月付", JY_MONTH_URL, parse_jygpu_h20_monthly),
        ("易方科贸", YF_URL, parse_yifang),
    ):
        try:
            found, stats = parse(fetch_html(url), now)
            rows.extend(found)
            statuses.append({"name": name, "url": url, "status": "有报价" if found else "无符合口径报价", "count": len(found)})
            print(f"{name}: {len(found)} exact 8-card monthly records; {stats}")
        except Exception as exc:
            statuses.append({"name": name, "url": url, "status": "采集异常:" + type(exc).__name__, "count": 0})
            print(f"{name}: fetch/parse failed ({type(exc).__name__})", file=sys.stderr)
    rows = dedupe(rows)
    coverage = len({(q["model"], q["vram_gb"]) for q in rows})
    print(f"Verified model coverage: {coverage}/{len(SPECS)}; {len(rows)} offers")
    data = {"generated_at": now.isoformat(), "unit": "CNY/server/month", "gpu_count": 8,
            "quotes": rows, "coverage": coverage, "sources": statuses,
            "missing_models": [f"{n} {v}GB" for n, v in SPECS if not any((q["model"], q["vram_gb"]) == (n, v) for q in rows)]}
    report = report_table(rows, now, statuses, previous)
    (output / "latest.md").write_text(report, encoding="utf-8")
    write_json(output / "latest.json", data)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
            stream.write(report)
    signature = sorted((quote_key(q), q["price_cny_server_month"], q.get("expires_at") or "") for q in rows)
    fingerprint = hashlib.sha256(json.dumps([signature, [(s["name"], s["status"]) for s in statuses]],
                                           ensure_ascii=False).encode("utf-8")).hexdigest()
    day = now.date().isoformat()
    notify = os.getenv("GPU_WHOLE_NOTIFY", "false").lower() == "true"
    # One daily status even without changes; also notify on quote/source changes.
    if notify and (state.get("fingerprint") != fingerprint or state.get("day") != day):
        title = "TrendRadar GPU 8卡整机月租" if rows else "TrendRadar GPU报价监控异常"
        lines = [now.strftime("%m-%d %H:%M 北京时间"),
                 "人民币/台/月，公开参考/挂牌价，非成交价；租期及库存需确认。",
                 f"本次覆盖 {coverage}/{len(SPECS)} 种配置。"]
        old = {quote_key(q): q for q in previous.get("quotes", [])}
        for name, vram in SPECS:
            matches = [r for r in rows if (r["model"], r["vram_gb"]) == (name, vram)]
            if name == "H20" and not matches:
                lines.append(f"H20 {vram}GB×8：暂无本次可核实整机月租")
            for q in matches:
                prior = old.get(quote_key(q))
                change = ""
                if prior and prior["price_cny_server_month"] != q["price_cny_server_month"]:
                    before = prior["price_cny_server_month"]
                    delta = q["price_cny_server_month"] - before
                    change = f" 同源{delta:+,}({delta / before:+.1%})"
                lines.append(f'{name} {vram}GB×8 ¥{q["price_cny_server_month"]:,}/月 · {q["provider"]}{change}'
                             + ("（" + q["rental_term"].split("；")[0] + "，官网预估）" if q["source_url"] == JY_MONTH_URL else ("（长租条件）" if "长租" in q["rental_term"] else "")))
        if not rows:
            lines.append("所有来源无可核实的本次整机月租；不会使用旧价冒充新价。")
            if previous.get("generated_at"):
                lines.append("上次有报价：" + previous["generated_at"][:16].replace("T", " ") + "；历史留存在运行附件。")
        lines.append("来源状态：" + "；".join(f'{s["name"]} {s["count"]}条 {s["status"]}' for s in statuses))
        lines.extend([SOURCES[0], JY_URL, JY_MONTH_URL, YF_URL])
        push_bark(os.environ.get("BARK_URL", ""), title, "\n".join(lines))
        write_json(state_path, {"fingerprint": fingerprint, "day": day})
    elif notify:
        print("Quote and source status unchanged; daily summary already sent.")
    if rows:
        write_json(good_path, data)
    return 0 if rows else 2


def self_test():
    now = datetime(2026, 12, 8, tzinfo=BEIJING)
    jy = """<h3>4090 24G X 8 裸金属服务器</h3><div>¥11500/月</div><div>¥9200/月</div><div>立即租用</div>
    <h3>5090 32G X 8 裸金属服务器</h3><div>¥2/小时</div><div>立即租用</div>
    <h3>910B 64G X 8 裸金属服务器</h3><div>¥21200/月</div>"""
    a, _ = parse_jygpu(jy, now)
    assert len(a) == 1 and a[0]["price_cny_server_month"] == 9200 and a[0]["expires_at"] is None
    yf = """<table><tr><th>系列</th><th>卡数</th><th>显存</th><th>定位</th><th>典型场景</th><th>参考价/月</th></tr>
    <tr><td>H100</td><td>8 卡</td><td>80GB HBM3</td><td>训练</td><td>AI</td><td>¥38000/月</td></tr>
    <tr><td>A100</td><td>4 卡</td><td>80GB</td><td>训练</td><td>AI</td><td>¥9000/月</td></tr>
    <tr><td>5090</td><td>8 卡</td><td>32GB</td><td>训练</td><td>AI</td><td>¥2/小时</td></tr>
    <tr><td>H20</td><td>8 卡</td><td>96GB</td><td>训练</td><td>AI</td><td>¥50000/台</td></tr></table>"""
    b, _ = parse_yifang(yf, now)
    assert len(b) == 1 and b[0]["model"] == "H100" and b[0]["price_cny_server_month"] == 38000
    assert len(dedupe(a + a + b)) == 2
    assert "暂无本次有效观测" in report_table([], now, [], {"quotes": a, "generated_at": now.isoformat()})
    assert "历史观测仅供参考" in report_table([], now, [], {"quotes": a, "generated_at": now.isoformat()})
    assert not parse_yifang("<table><tr><td>H100</td><td>8 卡</td><td>80GB</td><td>训练</td><td>AI</td><td>¥38000/月</td></tr></table>", now)[0]
    h20 = """<h3>NVIDIA H20 96GB × 8 裸金属服务器</h3><div>8卡/机</div>
    <div>预估单价</div><div>¥ <span>57000</span>元/台/月</div><div>适用：四川三区 · 8卡整机 · 整机月付</div><button>获取报价</button>
    <div>预估单价 ¥99999元/台/月 适用：其他区 · 8卡整机 · 整机月付</div>
    <h3>NVIDIA H20 141GB × 8 裸金属服务器</h3><div>8卡/机</div>
    <div>预估单价 ¥72000元/台/月</div><div>适用：陕西一区 · 8卡整机 · 整机月付</div><button>获取报价</button>
    <h3>NVIDIA H20 96GB × 4 裸金属服务器</h3><div>4卡/机</div>
    <div>预估单价 ¥1000元/台/月 适用：测试区 · 4卡整机 · 整机月付</div>
    <h3>NVIDIA H20 96GB × 8 裸金属服务器</h3><div>8卡/机</div>
    <div>预估单价 ¥5元/卡/小时 适用：测试区 · 8卡整机 · 整机月付</div><button>获取报价</button>"""
    hh, _ = parse_jygpu_h20_monthly(h20, now)
    assert [(q["vram_gb"], q["price_cny_server_month"]) for q in hh] == [(96, 57000), (141, 72000)]
    assert all(q["expires_at"] is None and q["gpu_count"] == 8 for q in hh)
    assert not parse_jygpu_h20_monthly("<h3>NVIDIA H20 96GB × 8 裸金属服务器</h3><div>8卡/机</div><button>获取报价</button><div>预估单价 ¥1000元/台/月 适用：其他区 · 8卡整机 · 整机月付</div>", now)[0]
    print("GPU quote parser, H20 96/141GB, and historical-label self-tests PASS")


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
    else:
        sys.exit(main())
