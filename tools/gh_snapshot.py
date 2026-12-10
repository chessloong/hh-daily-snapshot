# -*- coding: utf-8 -*-
"""官网「累计募捐额」每日快照 —— 云端采集端。

只依赖标准库，可在 GitHub Actions / 阿里云函数计算 / 任意 Linux 上直接跑。

为什么需要它：官网接口 https://owe-api.hhax.org/public/web/home/totalDonate
只返回「当前最新累计值」，不支持按日期回溯（date / endDate / day 参数均无效），
所以漏采一天，那天的逐日金额就永久不可拆分。这里每天把快照落一份，
本地再按 end_date 差分入库，作为「机器没开机」时的取证备份。

输出：snapshots/YYYY-MM.csv
  end_date,donate_amount,over_amount,over_end_date,first_captured,last_captured,seen_count
  - end_date       官网 endDateStr（通常滞后 1~2 天），是数据日，不是采集日
  - donate_amount  官网 donateAmount，本年累计（元）
  - over_amount    官网 overAmount，历年累计（元）
  - first_captured 首次抓到该数据日的时刻（+08:00）
  - last_captured  最后一次确认的时刻
  - seen_count     该数据日被采到的次数（>1 说明当天有多次采集，属正常双保险）
"""
from __future__ import annotations

import csv
import datetime
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

API_URL = "https://owe-api.hhax.org/public/web/home/totalDonate"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.hhax.org/",
    # x-domain 是必须的：缺了它接口会返回 {"code":0,"msg":"success","data":{}}
    "x-domain": "www.hhax.org",
    "Accept": "application/json, text/plain, */*",
}
ROOT = Path(__file__).resolve().parent.parent
SNAP_DIR = ROOT / "snapshots"
CSV_FIELDS = [
    "end_date",
    "donate_amount",
    "over_amount",
    "over_end_date",
    "first_captured",
    "last_captured",
    "seen_count",
]


def now_cn() -> str:
    tz = datetime.timezone(datetime.timedelta(hours=8))
    return datetime.datetime.now(tz).strftime("%Y-%m-%dT%H:%M:%S+08:00")


def fetch_total(retries: int = 3, wait: int = 5) -> dict:
    """取一次官网累计值。空 data 视为失败（WAF 拦截或接口异常），重试。"""
    last_err = None
    for i in range(1, retries + 1):
        try:
            req = urllib.request.Request(API_URL, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=25) as resp:
                body = resp.read().decode("utf-8", "replace")
            data = json.loads(body)
            payload = data.get("data") or {}
            if not str(payload.get("endDateStr") or "").strip():
                raise ValueError(f"返回空数据：{body[:200]}")
            print(f"[ok] 第 {i} 次请求成功：{str(payload)[:180]}")
            return payload
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            print(f"[warn] 第 {i} 次失败：{exc}", file=sys.stderr)
            if i < retries:
                time.sleep(wait)
    raise SystemExit(f"[fail] 连续 {retries} 次失败：{last_err}")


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


def norm_date(value: str) -> str:
    return str(value or "").strip().replace(".", "-").replace("/", "-")


def upsert_row(path: Path, row: dict) -> str:
    """按 end_date 幂等写入月度 CSV，返回 'new' / 'update' / 'same'。"""
    rows: list[dict] = []
    if path.exists():
        # utf-8-sig：兼容手工另存带 BOM 的 CSV
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.DictReader(fh))

    for old in rows:
        if norm_date(old.get("end_date", "")) == row["end_date"]:
            same_amt = str(old.get("donate_amount", "")) == row["donate_amount"]
            old["last_captured"] = row["last_captured"]
            try:
                old["seen_count"] = str(int(old.get("seen_count") or 1) + 1)
            except ValueError:
                old["seen_count"] = "2"
            status = "same" if same_amt else "update"
            if not same_amt:
                old["donate_amount"] = row["donate_amount"]
                old["over_amount"] = row["over_amount"]
                old["over_end_date"] = row["over_end_date"]
            with path.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
                writer.writeheader()
                writer.writerows(rows)
            return status

    rows.append(row)
    rows.sort(key=lambda r: norm_date(r.get("end_date", "")))
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    return "new"


def main() -> int:
    payload = fetch_total()

    end_date = norm_date(payload.get("endDateStr"))
    donate = to_num(payload.get("donateAmount"))
    over = to_num(payload.get("overAmount"))
    over_end = norm_date(payload.get("overEndDateStr"))

    if not end_date or donate is None:
        raise SystemExit(f"[fail] 字段解析失败：{payload}")

    stamp = now_cn()
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    csv_path = SNAP_DIR / f"{end_date[:7]}.csv"
    row = {
        "end_date": end_date,
        "donate_amount": f"{donate:.2f}",
        "over_amount": "" if over is None else f"{over:.2f}",
        "over_end_date": over_end,
        "first_captured": stamp,
        "last_captured": stamp,
        "seen_count": "1",
    }
    status = upsert_row(csv_path, row)

    latest = {
        "captured_at": stamp,
        "end_date": end_date,
        "donate_amount": donate,
        "over_amount": over,
        "over_end_date": over_end,
        "csv": str(csv_path.relative_to(ROOT)).replace("\\", "/"),
        "status": status,
    }
    (SNAP_DIR / "latest.json").write_text(
        json.dumps(latest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"[done] {status} 数据日={end_date} 本年累计={donate:,.2f} 历年累计={over} -> {csv_path}")

    # GitHub Actions 里把结果写进 job summary，方便一眼看
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(
                f"### 官网累计额快照\n\n"
                f"- 数据日（endDateStr）：**{end_date}**\n"
                f"- 本年累计：**{donate:,.2f}** 元\n"
                f"- 历年累计：{over if over is not None else '—'}\n"
                f"- 写入：`{csv_path.name}`（{status}）\n"
                f"- 采集时刻：{stamp}\n"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())