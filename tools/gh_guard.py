# -*- coding: utf-8 -*-
"""双数据值守：检查云端采集是否还在正常出货。

三件事：
  1. 阿里云 OSS 的 snap/ 目录里，最新快照是不是 5 小时内写的（采集 4 小时一轮）
  2. 云端最新 JSON 里，官网和月捐两个源是不是都 ok
  3. 本仓库自己的 snapshots 有没有断更超过 30 小时

任一项不达标就在本仓库开一个 issue 提醒（同标题只开一个，不刷屏）。

环境变量：
  OSS_AK / OSS_SK / OSS_BUCKET / OSS_ENDPOINT   只读密钥，可缺省
  GITHUB_TOKEN / GITHUB_REPOSITORY               Actions 自带，可缺省

只依赖标准库。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import formatdate
from pathlib import Path

CST = timezone(timedelta(hours=8))
ROOT = Path(__file__).resolve().parent.parent
SNAP_DIR = ROOT / "snapshots"

MAX_OSS_AGE_H = 5        # 云端快照最大允许陈旧 5 小时（采集 4 小时一轮，留 1 小时余量）
MAX_LOCAL_AGE_H = 30     # 本仓库快照最大允许陈旧 30 小时
TIMEOUT = 25
ISSUE_LABEL = "guard"


# ---------------------------------------------------------------- OSS

def _oss_cfg() -> dict | None:
    keys = ("OSS_AK", "OSS_SK", "OSS_BUCKET", "OSS_ENDPOINT")
    cfg = {k: (os.environ.get(k) or "").strip() for k in keys}
    if all(cfg.values()):
        return cfg
    return None


def _auth(cfg: dict, method: str, key: str) -> tuple[str, str]:
    date = formatdate(usegmt=True)
    resource = "/%s/%s" % (cfg["OSS_BUCKET"], key)
    string_to_sign = "%s\n\n\n%s\n%s" % (method, date, resource)
    sig = base64.b64encode(
        hmac.new(cfg["OSS_SK"].encode("utf-8"),
                 string_to_sign.encode("utf-8"), hashlib.sha1).digest()
    ).decode()
    return date, "OSS %s:%s" % (cfg["OSS_AK"], sig)


def _tag(e) -> str:
    """OSS 返回的 XML 有时不带 xmlns，按标签本地名匹配。"""
    return e.tag.split("}")[-1]


def oss_list(cfg: dict, prefix: str) -> list[str]:
    keys, marker = [], ""
    while True:
        params = {"prefix": prefix, "max-keys": "1000"}
        if marker:
            params["marker"] = marker
        qs = urllib.parse.urlencode(sorted(params.items()))
        date, auth = _auth(cfg, "GET", "")
        url = "https://%s.%s/?%s" % (cfg["OSS_BUCKET"], cfg["OSS_ENDPOINT"], qs)
        req = urllib.request.Request(url)
        req.add_header("Date", date)
        req.add_header("Authorization", auth)
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            root = ET.fromstring(resp.read())
        page, truncated = [], False
        for node in root.iter():
            name = _tag(node)
            if name == "IsTruncated":
                truncated = (node.text or "").strip() == "true"
            elif name == "Contents":
                for child in node:
                    if _tag(child) == "Key" and child.text:
                        page.append(child.text)
        keys.extend(page)
        if not truncated or not page:
            break
        marker = page[-1]
    return sorted(keys)


def oss_get_json(cfg: dict, key: str) -> dict:
    date, auth = _auth(cfg, "GET", key)
    url = "https://%s.%s/%s" % (cfg["OSS_BUCKET"], cfg["OSS_ENDPOINT"], key)
    req = urllib.request.Request(url)
    req.add_header("Date", date)
    req.add_header("Authorization", auth)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def check_oss(problems: list[str], notes: list[str]) -> None:
    cfg = _oss_cfg()
    if not cfg:
        notes.append("OSS 密钥未配置，跳过云端检查")
        return
    now = datetime.now(CST)
    keys: list[str] = []
    for back in range(0, 3):
        day = (now - timedelta(days=back)).strftime("%Y-%m-%d")
        keys = oss_list(cfg, "snap/%s/" % day)
        if keys:
            break
    if not keys:
        problems.append("OSS 里最近三天没有任何快照，云端采集疑似完全停摆")
        return

    latest = keys[-1]
    # snap/YYYY-MM-DD/HH.json
    try:
        part = latest.split("/")
        ts = datetime.strptime("%s %s" % (part[1], part[2].replace(".json", "")),
                               "%Y-%m-%d %H").replace(tzinfo=CST)
    except Exception:
        problems.append("最新快照 key 格式异常：%s" % latest)
        return
    age = (now - ts).total_seconds() / 3600.0
    if age > MAX_OSS_AGE_H:
        problems.append("云端最新快照 %s 已 %.1f 小时未更新（阈值 %d 小时）"
                        % (latest, age, MAX_OSS_AGE_H))
    else:
        notes.append("云端最新快照 %s，%.1f 小时前" % (latest, age))

    try:
        body = oss_get_json(cfg, latest)
    except Exception as exc:  # noqa: BLE001
        problems.append("读取最新快照失败：%s: %s" % (type(exc).__name__, exc))
        return

    bb = body.get("bangbang") or {}
    off = body.get("official") or {}
    if not bb.get("ok"):
        problems.append("云端月捐抓取失败：%s" % bb.get("error", "未知"))
    else:
        notes.append("云端月捐 %.2f 元 / %d 人次"
                     % (bb.get("cum_cents", 0) / 100.0, bb.get("cum_count", 0)))
    if not off.get("ok"):
        problems.append("云端官网抓取失败：%s" % off.get("error", "未知"))
    else:
        notes.append("云端官网数据日 %s，本年 %.2f 元"
                     % (off.get("data_date"), (off.get("year_cum_cents") or 0) / 100.0))


# ---------------------------------------------------------------- 本仓库

def check_local(problems: list[str], notes: list[str]) -> None:
    p = SNAP_DIR / "latest.json"
    if not p.exists():
        problems.append("本仓库 snapshots/latest.json 不存在")
        return
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        ts = datetime.strptime(data["captured_at"][:19], "%Y-%m-%dT%H:%M:%S")
    except Exception as exc:  # noqa: BLE001
        problems.append("本仓库 latest.json 解析失败：%s" % exc)
        return
    age = (datetime.now(CST).replace(tzinfo=None) - ts).total_seconds() / 3600.0
    if age > MAX_LOCAL_AGE_H:
        problems.append("本仓库快照已 %.1f 小时未更新（阈值 %d 小时），Actions 可能没跑"
                        % (age, MAX_LOCAL_AGE_H))
    else:
        notes.append("本仓库快照 %.1f 小时前更新" % age)

    mon = data.get("monthly") or {}
    if not mon.get("ok"):
        problems.append("本仓库月捐抓取失败：%s" % mon.get("error", "未知"))


# ---------------------------------------------------------------- issue

def gh(method: str, path: str, payload: dict | None = None):
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        return None
    req = urllib.request.Request(
        "https://api.github.com" + path,
        data=json.dumps(payload).encode("utf-8") if payload else None,
        method=method,
    )
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "hh-guard")
    with urllib.request.urlopen(req, timeout=25) as resp:
        body = resp.read()
        return json.loads(body) if body else {}


def open_issue(problems: list[str], notes: list[str]) -> None:
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not repo or not os.environ.get("GITHUB_TOKEN"):
        print("[skip] 无 GitHub 环境，不建 issue")
        return
    title = "[值守] 采集异常 %s" % datetime.now(CST).strftime("%Y-%m-%d")
    try:
        existing = gh("GET", "/repos/%s/issues?state=open&labels=%s&per_page=20"
                      % (repo, ISSUE_LABEL)) or []
        for it in existing:
            if it.get("title") == title:
                print("[skip] 今日 issue 已存在：#%s" % it.get("number"))
                return
    except urllib.error.HTTPError as exc:
        print("[warn] 查询 issue 失败：%s" % exc)

    body = "自动值守发现以下问题：\n\n" + "\n".join("- " + p for p in problems)
    if notes:
        body += "\n\n正常项：\n\n" + "\n".join("- " + n for n in notes)
    body += "\n\n---\n由 `tools/gh_guard.py` 自动生成。"
    try:
        gh("POST", "/repos/%s/issues" % repo, {
            "title": title, "body": body, "labels": [ISSUE_LABEL],
        })
        print("[ok] 已开 issue：%s" % title)
    except urllib.error.HTTPError as exc:
        print("[warn] 开 issue 失败：%s %s" % (exc.code, exc.read()[:200]))


def main() -> int:
    problems: list[str] = []
    notes: list[str] = []

    for fn in (check_oss, check_local):
        try:
            fn(problems, notes)
        except Exception as exc:  # noqa: BLE001
            problems.append("%s 执行异常：%s: %s" % (fn.__name__, type(exc).__name__, exc))

    print("=" * 50)
    for n in notes:
        print("  [ok] " + n)
    for p in problems:
        print("  [!]  " + p)
    print("=" * 50)

    if problems:
        open_issue(problems, notes)
        return 1
    print("全部正常")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())