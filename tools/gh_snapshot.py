# -*- coding: utf-8 -*-
"""官网累计额 + 帮帮月捐累计 —— 云端双数据快照。

只依赖标准库，可在 GitHub Actions / 阿里云函数计算 / 任意 Linux 上直接跑。

为什么需要它：
  - 官网 https://owe-api.hhax.org/public/web/home/totalDonate 只返回当前累计值，
    不支持按日期回溯，漏采一天那天的逐日金额就永久不可拆分。
  - 帮帮项目页 https://donate.bangbangwang.cn/p/calxnremov5gy0ox8gvl4019z84pwq23
    同样只给累计金额与累计人次，没有按日明细。
  两边都只能靠高频快照留证，本机再按数据日差分入库。

输出：
  snapshots/YYYY-MM.csv            官网，按数据日（endDateStr）
    end_date,donate_amount,over_amount,over_end_date,first_captured,last_captured,seen_count
  snapshots/monthly/YYYY-MM.csv    帮帮月捐，按采集日
    data_date,cum_amount,cum_count,first_captured,last_captured,seen_count
  snapshots/latest.json            两源最近一次结果
"""
from __future__ import annotations

import csv
import datetime
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

OFFICIAL_URL = "https://owe-api.hhax.org/public/web/home/totalDonate"
BB_URL = "https://donate.bangbangwang.cn/p/calxnremov5gy0ox8gvl4019z84pwq23"

HEADERS_OFFICIAL = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.hhax.org/",
    # x-domain 是必须的：缺了它接口会返回 {"code":0,"msg":"success","data":{}}
    "x-domain": "www.hhax.org",
    "Accept": "application/json, text/plain, */*",
}
HEADERS_BB = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

AMT_RE = re.compile(r'<span class="ui primary text">([\d,]+\.\d{2})</span>')
CNT_RE = re.compile(r'<span class="ui darker grey text">([\d,]+)</span>')

MIN_AMOUNT_YUAN = 100000000      # 合理下限 1 亿元
MIN_COUNT = 1000000              # 合理下限 100 万人次

ROOT = Path(__file__).resolve().parent.parent
SNAP_DIR = ROOT / "snapshots"
MONTH_DIR = SNAP_DIR / "monthly"

OFFICIAL_FIELDS = [
    "end_date", "donate_amount", "over_amount", "over_end_date",
    "first_captured", "last_captured", "seen_count",
]
MONTHLY_FIELDS = [
    "data_date", "cum_amount", "cum_count",
    "first_captured", "last_captured", "seen_count",
]


def now_cn() -> str:
    tz = datetime.timezone(datetime.timedelta(hours=8))
    return datetime.datetime.now(tz).strftime("%Y-%m-%dT%H:%M:%S+08:00")


def norm_date(value: str) -> str:
    return str(value or "").strip().replace(".", "-").replace("/", "-")


def to_num(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).replace(",", "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def fetch_official(retries: int = 3, wait: int = 5) -> dict:
    """取一次官网累计值。空 data 视为失败（WAF 拦截或接口异常），重试。"""
    last_err = None
    for i in range(1, retries + 1):
        try:
            req = urllib.request.Request(OFFICIAL_URL, headers=HEADERS_OFFICIAL)
            with urllib.request.urlopen(req, timeout=25) as resp:
                body = resp.read().decode("utf-8", "replace")
            data = json.loads(body)
            payload = data.get("data") or {}
            if not str(payload.get("endDateStr") or "").strip():
                raise ValueError(f"返回空数据：{body[:200]}")
            print(f"[official] 第 {i} 次成功：{str(payload)[:160]}")
            return payload
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            print(f"[official] 第 {i} 次失败：{exc}", file=sys.stderr)
            if i < retries:
                time.sleep(wait)
    raise RuntimeError(f"官网连续 {retries} 次失败：{last_err}")


def fetch_bangbang(retries: int = 3, wait: int = 5) -> tuple[float, int]:
    """取帮帮累计金额（元）与累计人次。"""
    last_err = None
    for i in range(1, retries + 1):
        try:
            req = urllib.request.Request(BB_URL, headers=HEADERS_BB)
            with urllib.request.urlopen(req, timeout=25) as resp:
                html = resp.read().decode("utf-8", "replace")
            m_amt = AMT_RE.search(html)
            m_cnt = CNT_RE.search(html)
            if not (m_amt and m_cnt):
                raise ValueError(f"页面结构未匹配，长度 {len(html)}")
            yuan = float(m_amt.group(1).replace(",", ""))
            cnt = int(m_cnt.group(1).replace(",", ""))
            if yuan < MIN_AMOUNT_YUAN or cnt < MIN_COUNT:
                raise ValueError(f"数值异常：{yuan} 元 / {cnt} 人次")
            print(f"[bangbang] 第 {i} 次成功：{yuan:,.2f} 元 / {cnt} 人次")
            return yuan, cnt
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            print(f"[bangbang] 第 {i} 次失败：{exc}", file=sys.stderr)
            if i < retries:
                time.sleep(wait)
    raise RuntimeError(f"帮帮连续 {retries} 次失败：{last_err}")


def upsert_row(path: Path, row: dict, key_field: str, fields: list[str]) -> str:
    """按 key_field 幂等写入月度 CSV，返回 'new' / 'update' / 'same'。"""
    rows: list[dict] = []
    if path.exists():
        # utf-8-sig：兼容手工另存带 BOM 的 CSV
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.DictReader(fh))

    for old in rows:
        if norm_date(old.get(key_field, "")) == row[key_field]:
            prev_val = old.get(fields[1], "")
            old["last_captured"] = row["last_captured"]
            try:
                old["seen_count"] = str(int(old.get("seen_count") or 1) + 1)
            except ValueError:
                old["seen_count"] = "2"
            same = str(prev_val) == str(row[fields[1]])
            if not same:
                for f in fields[1:]:
                    old[f] = row[f]
            with path.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=fields)
                writer.writeheader()
                writer.writerows(rows)
            return "same" if same else "update"

    rows.append(row)
    rows.sort(key=lambda r: norm_date(r.get(key_field, "")))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return "new"


def main() -> int:
    stamp = now_cn()
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    latest = {"captured_at": stamp, "official": {"ok": False}, "monthly": {"ok": False}}
    failed = []

    # ---- 官网 ----
    try:
        payload = fetch_official()
        end_date = norm_date(payload.get("endDateStr"))
        donate = to_num(payload.get("donateAmount"))
        over = to_num(payload.get("overAmount"))
        over_end = norm_date(payload.get("overEndDateStr"))
        if not end_date or donate is None:
            raise ValueError(f"字段解析失败：{payload}")
        row = {
            "end_date": end_date,
            "donate_amount": f"{donate:.2f}",
            "over_amount": "" if over is None else f"{over:.2f}",
            "over_end_date": over_end,
            "first_captured": stamp,
            "last_captured": stamp,
            "seen_count": "1",
        }
        csv_path = SNAP_DIR / f"{end_date[:7]}.csv"
        status = upsert_row(csv_path, row, "end_date", OFFICIAL_FIELDS)
        latest["official"] = {
            "ok": True, "data_date": end_date, "year_amount": donate,
            "over_amount": over, "status": status,
        }
        print(f"[done] 官网 {status} 数据日={end_date} 本年={donate:,.2f} 历年={over}")
    except Exception as exc:  # noqa: BLE001
        latest["official"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        failed.append("官网")
        print(f"[fail] 官网：{exc}", file=sys.stderr)

    # ---- 帮帮月捐 ----
    try:
        yuan, cnt = fetch_bangbang()
        day = datetime.datetime.now(
            datetime.timezone(datetime.timedelta(hours=8))
        ).strftime("%Y-%m-%d")
        row = {
            "data_date": day,
            "cum_amount": f"{yuan:.2f}",
            "cum_count": str(cnt),
            "first_captured": stamp,
            "last_captured": stamp,
            "seen_count": "1",
        }
        csv_path = MONTH_DIR / f"{day[:7]}.csv"
        status = upsert_row(csv_path, row, "data_date", MONTHLY_FIELDS)
        latest["monthly"] = {
            "ok": True, "data_date": day, "cum_amount": yuan,
            "cum_count": cnt, "status": status,
        }
        print(f"[done] 月捐 {status} 数据日={day} 累计={yuan:,.2f} 元 / {cnt:,} 人次")
    except Exception as exc:  # noqa: BLE001
        latest["monthly"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        failed.append("月捐")
        print(f"[fail] 月捐：{exc}", file=sys.stderr)

    (SNAP_DIR / "latest.json").write_text(
        json.dumps(latest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # GitHub Actions 里把结果写进 job summary，方便一眼看
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        off, mon = latest["official"], latest["monthly"]
        if off.get("ok"):
            off_line = "- 官网：✅ 数据日 **{}**，本年累计 **{:,.2f}** 元".format(
                off["data_date"], off["year_amount"])
        else:
            off_line = "- 官网：❌ {}".format(off.get("error", ""))
        if mon.get("ok"):
            mon_line = "- 月捐：✅ 累计 **{:,.2f}** 元 / **{:,.0f}** 人次".format(
                mon["cum_amount"], mon["cum_count"])
        else:
            mon_line = "- 月捐：❌ {}".format(mon.get("error", ""))
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("### 双数据快照\n\n")
            fh.write(off_line + "\n")
            fh.write(mon_line + "\n")
            fh.write("- 采集时刻：{}\n".format(stamp))

    if failed:
        print(f"[warn] 失败源：{', '.join(failed)}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())