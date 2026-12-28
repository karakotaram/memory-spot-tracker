"""Send the weekly memory price email (enterprise-relevant products) via Gmail SMTP."""

import csv
import logging
import os
import smtplib
from datetime import date, datetime, timedelta, timezone
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Optional

from scraper.stocks import fetch_week_returns

logger = logging.getLogger(__name__)

TEMPLATE_PATH = Path(__file__).parent / "templates" / "weekly_report.html"
DATA_DIR = Path(__file__).parent.parent / "data"

EQUITY_TICKERS = ["MU", "EWY", "SNDK", "WDC", "STX"]

# (product, csv file, display name, what it gauges, source page)
PRODUCTS = [
    ("DDR5 RDIMM 32GB 4800/5600", "dram_spot.csv", "DDR5 RDIMM 32GB",
     "Server module spot · weekly · best spot gauge for server DRAM",
     "https://www.trendforce.com/price/dram/module_spot"),
    ("DDR5 16Gb (2Gx8) 4800/5600", "dram_spot.csv", "DDR5 16Gb chip",
     "Chip spot · daily · confirms the RDIMM signal",
     "https://www.trendforce.com/price/dram/dram_spot"),
    ("512Gb TLC", "nand_spot.csv", "512Gb TLC wafer",
     "Wafer spot · weekly · channel market, weak proxy for enterprise SSD",
     "https://www.trendforce.com/price/flash/wafer_spot"),
    ("256Gb TLC", "nand_spot.csv", "256Gb TLC wafer",
     "Wafer spot · weekly · channel market, weak proxy for enterprise SSD",
     "https://www.trendforce.com/price/flash/wafer_spot"),
]


def _series(csv_name: str, product: str) -> list[tuple[date, float, float, float]]:
    """[(date, avg, low, high), ...] sorted by date."""
    out = []
    with open(DATA_DIR / csv_name) as f:
        for r in csv.DictReader(f):
            if r["product"] != product:
                continue
            try:
                d, avg = date.fromisoformat(r["date"]), float(r["session_avg"])
            except (TypeError, ValueError):
                continue
            # Backfilled history (e.g. digitized RDIMM chart points) may lack a range.
            low = float(r["daily_low"]) if r.get("daily_low") else None
            high = float(r["daily_high"]) if r.get("daily_high") else None
            out.append((d, avg, low, high))
    return sorted(out)


def _value_on_or_before(series, target: date) -> Optional[float]:
    vals = [v for d, v, _, _ in series if d <= target]
    return vals[-1] if vals else None


def _pct(new: Optional[float], old: Optional[float]) -> Optional[float]:
    return (new / old - 1) * 100 if new and old else None


def build_rows() -> list[dict]:
    """Latest print plus 1-week and 3-month changes for each tracked product."""
    rows = []
    for product, csv_name, name, gauge, url in PRODUCTS:
        s = _series(csv_name, product)
        if not s:
            continue
        d, avg, low, high = s[-1]
        rows.append({
            "name": name, "gauge": gauge, "url": url, "date": d.isoformat(),
            "avg": avg, "low": low, "high": high,
            "chg_1w": _pct(avg, _value_on_or_before(s, d - timedelta(days=7))),
            "chg_3m": _pct(avg, _value_on_or_before(s, d - timedelta(days=91))),
            "peak": max(v for dd, v, _, _ in s if dd >= d - timedelta(days=182)),
        })
    return rows


def _change_cell(pct: Optional[float]) -> str:
    if pct is None:
        return '<td align="right" style="padding:8px; border-bottom:1px solid #eee; color:#6c757d;">n/a</td>'
    color, arrow = ("#28a745", "&#9650;") if pct > 0 else ("#dc3545", "&#9660;") if pct < 0 else ("#6c757d", "&#8212;")
    return (f'<td align="right" style="padding:8px; border-bottom:1px solid #eee;">'
            f'<span style="color:{color}; font-weight:600;">{arrow} {pct:+.1f}%</span></td>')


def _price_row(r: dict) -> str:
    fmt = (lambda v: f"{v:,.0f}") if r["avg"] >= 100 else (lambda v: f"{v:,.2f}")
    off_peak = (r["avg"] / r["peak"] - 1) * 100 if r["peak"] else 0
    return (
        '<tr>'
        f'<td style="padding:8px; border-bottom:1px solid #eee;">'
        f'<a href="{r["url"]}" style="color:#2563eb; text-decoration:none; font-weight:600;">{r["name"]}</a>'
        f'<div style="color:#6c757d; font-size:11px; margin-top:2px;">{r["gauge"]}</div></td>'
        f'<td align="right" style="padding:8px; border-bottom:1px solid #eee; font-family:monospace;">{fmt(r["avg"])}'
        f'<div style="color:#6c757d; font-size:11px; white-space:nowrap;">{off_peak:+.0f}% vs 6M high</div></td>'
        f'{_change_cell(r["chg_1w"])}{_change_cell(r["chg_3m"])}'
        f'<td align="right" style="padding:8px; border-bottom:1px solid #eee; font-family:monospace; color:#6c757d; white-space:nowrap;">{r["date"]}</td>'
        '</tr>'
    )


def _equity_row(s: dict) -> str:
    return (
        '<tr>'
        f'<td style="padding:8px; border-bottom:1px solid #eee;"><a href="https://finance.yahoo.com/quote/{s["ticker"]}" '
        f'style="color:#2563eb; text-decoration:none; font-weight:600;">{s["ticker"]}</a></td>'
        f'<td align="right" style="padding:8px; border-bottom:1px solid #eee; font-family:monospace;">{s["price"]:,.2f}</td>'
        f'{_change_cell(s["return_1w"])}'
        '</tr>'
    )


def _chart_img(cid: str, alt: str, available: set) -> str:
    if cid not in available:
        return ""
    return (f'<img src="cid:{cid}" width="540" alt="{alt}" '
            'style="display:block; width:100%; max-width:540px; height:auto; '
            'margin:4px 0 14px; border:1px solid #eee; border-radius:6px;">')


def build_html(rows: list[dict], equities: list[dict], chart_cids: set, report_date: str) -> str:
    template = TEMPLATE_PATH.read_text()
    dram = [r for r in rows if "TLC" not in r["name"]]
    nand = [r for r in rows if "TLC" in r["name"]]
    if equities:
        equity_rows = "\n".join(_equity_row(e) for e in equities)
        equities_as_of = max(e["as_of"] for e in equities)
    else:
        equity_rows = ('<tr><td colspan="3" style="padding:8px; color:#6c757d; font-style:italic;">'
                       'Equity data unavailable.</td></tr>')
        equities_as_of = "Unknown"
    html = template.replace("{{report_date}}", report_date)
    html = html.replace("{{dram_chart}}", _chart_img("dram_chart", "DRAM — last 6 months", chart_cids))
    html = html.replace("{{nand_chart}}", _chart_img("nand_chart", "NAND — last 6 months", chart_cids))
    html = html.replace("{{dram_rows}}", "\n".join(_price_row(r) for r in dram))
    html = html.replace("{{nand_rows}}", "\n".join(_price_row(r) for r in nand))
    html = html.replace("{{equity_rows}}", equity_rows)
    html = html.replace("{{equities_as_of}}", equities_as_of)
    return html


def send_weekly_report(recipients: list[str]):
    """Build and send the weekly price report."""
    gmail_user = os.environ.get("GMAIL_USER")
    gmail_password = os.environ.get("GMAIL_APP_PASSWORD")
    if not gmail_user or not gmail_password:
        raise ValueError("GMAIL_USER and GMAIL_APP_PASSWORD env vars must be set")

    report_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    rows = build_rows()
    equities = fetch_week_returns(EQUITY_TICKERS)
    try:  # charts are never fatal — the email still sends with tables
        from email_report.charts import generate_charts
        charts = generate_charts()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Chart generation unavailable, sending tables only: {e}")
        charts = {}

    html = build_html(rows, equities, set(charts.keys()), report_date)

    msg = MIMEMultipart("related")
    msg["Subject"] = f"Weekly Memory Prices – {report_date}"
    msg["From"] = gmail_user
    msg["To"] = ", ".join(recipients)
    body = MIMEMultipart("alternative")

    plain = [f"Weekly Memory Price Update – {report_date}", ""]
    for r in rows:
        c1 = f"{r['chg_1w']:+.1f}%" if r["chg_1w"] is not None else "n/a"
        c3 = f"{r['chg_3m']:+.1f}%" if r["chg_3m"] is not None else "n/a"
        plain.append(f"{r['name']:18s} ${r['avg']:,.2f}  1W {c1:>7s}  3M {c3:>7s}  (as of {r['date']})")
    if equities:
        plain += ["", f"Memory equities – 1W total return (as of {max(e['as_of'] for e in equities)}):"]
        plain += [f"  {e['ticker']:6s} ${e['price']:,.2f}  {e['return_1w']:+.2f}%" for e in equities]
    plain += ["", "Sources: TrendForce, Yahoo Finance"]
    body.attach(MIMEText("\n".join(plain), "plain"))
    body.attach(MIMEText(html, "html"))
    msg.attach(body)

    for cid, png in charts.items():
        img = MIMEImage(png, _subtype="png")
        img.add_header("Content-ID", f"<{cid}>")
        img.add_header("Content-Disposition", "inline", filename=f"{cid}.png")
        msg.attach(img)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(gmail_user, gmail_password)
        server.sendmail(gmail_user, recipients, msg.as_string())
    logger.info(f"Weekly email sent to {recipients}")
