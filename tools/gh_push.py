# -*- coding: utf-8 -*-
"""把 cloud-snapshot 目录推成一个 GitHub 仓库，并手动触发一次采集验证。

为什么要走 API 而不是 git push：本机访问 github.com 的 git 传输会被 RST
（`curl 56 Connection was reset`），但 api.github.com 可达。

前置：环境变量 GITHUB_TOKEN（classic token，勾 repo + workflow）。
用法：
    py -X utf8 tools/gh_push.py --repo hh-daily-snapshot
    py -X utf8 tools/gh_push.py --repo hh-daily-snapshot --watch
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
API = "https://api.github.com"


def collect_files() -> list[str]:
    """动态收集要上传的文件：以后新增月份 CSV 不用再改这里。"""
    out = ["README.md", ".gitattributes"]
    snap = ROOT / "snapshots"
    if snap.exists():
        for p in sorted(snap.rglob("*.csv")):
            out.append(p.relative_to(ROOT).as_posix())
        latest = snap / "latest.json"
        if latest.exists():
            out.append("snapshots/latest.json")
    for p in sorted((ROOT / "tools").glob("*.py")):
        out.append(p.relative_to(ROOT).as_posix())
    for p in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        out.append(p.relative_to(ROOT).as_posix())
    return out


def token() -> str:
    tok = os.environ.get("GITHUB_TOKEN", "").strip()
    if not tok:
        raise SystemExit("[fail] 环境变量 GITHUB_TOKEN 为空")
    return tok


def call(method: str, path: str, payload: dict | None = None, raw: bool = False):
    url = path if path.startswith("http") else API + path
    data = None
    headers = {
        "Authorization": f"Bearer {token()}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "hh-push",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=40) as resp:
            body = resp.read()
            return body if raw else (json.loads(body) if body else {})
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        raise SystemExit(f"[fail] {method} {url} -> {exc.code} {detail}") from exc


def get_file_sha(repo: str, path: str, branch: str = "main") -> str | None:
    url = f"/repos/{repo}/contents/{path}?ref={branch}"
    try:
        info = call("GET", url)
        return info.get("sha")
    except SystemExit:
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="hh-daily-snapshot", help="仓库名（不含 owner）")
    ap.add_argument("--private", action="store_true", default=True)
    ap.add_argument("--watch", action="store_true", help="触发后等待并打印日志")
    ap.add_argument("--skip-dispatch", action="store_true")
    args = ap.parse_args()

    user = call("GET", "/user")
    owner = user["login"]
    full = f"{owner}/{args.repo}"
    print(f"[info] 账号 {owner}，目标仓库 {full}")

    # 1) 建仓库（已存在则复用）
    try:
        repo_info = call("GET", f"/repos/{full}")
        print(f"[skip] 仓库已存在：{repo_info['html_url']}")
    except SystemExit:
        repo_info = call("POST", "/user/repos", {
            "name": args.repo,
            "private": True,
            "description": "官网累计募捐额每日快照（仅数据留证，不含业务库）",
            "auto_init": False,
        })
        print(f"[new] 已创建私有仓库：{repo_info['html_url']}")

    default_branch = repo_info.get("default_branch") or "main"

    # 2) 逐文件上传（Contents API）
    files = collect_files()
    print(f"[info] 待上传 {len(files)} 个文件")
    for rel in files:
        src = ROOT / rel
        if not src.exists():
            print(f"[warn] 跳过缺失文件 {rel}")
            continue
        content = base64.b64encode(src.read_bytes()).decode("ascii")
        sha = get_file_sha(full, rel, default_branch)
        payload = {
            "message": f"sync {rel}",
            "content": content,
            "branch": default_branch,
        }
        if sha:
            payload["sha"] = sha
        call("PUT", f"/repos/{full}/contents/{rel}", payload)
        print(f"[put] {rel}")

    print(f"[done] 文件已上传：{repo_info['html_url']}")
    print(f"[next] 本地回补：py -X utf8 sync_snapshot.py --repo {full} --dry-run")

    if args.skip_dispatch:
        return 0

    # 3) 手动触发一次（两个 workflow 都跑一遍，验证新代码）
    time.sleep(2)
    for wf in ("daily-snapshot.yml", "guard.yml"):
        try:
            call("POST", f"/repos/{full}/actions/workflows/{wf}/dispatches",
                 {"ref": default_branch})
            print(f"[run] 已触发 {wf}")
        except SystemExit as exc:
            # guard 可能还没被 Actions 识别（刚上传的 workflow），不算致命
            print(f"[warn] 触发 {wf} 失败：{exc}")
    print("[run] 等待 Actions 结果…")

    if not args.watch:
        return 0

    run_id = None
    for _ in range(20):
        time.sleep(6)
        runs = call("GET", f"/repos/{full}/actions/runs?per_page=3")
        items = runs.get("workflow_runs") or []
        if items:
            run_id = items[0]["id"]
            status = items[0]["status"]
            print(f"  run {run_id} status={status}")
            if status == "completed":
                print(f"[result] conclusion={items[0]['conclusion']} url={items[0]['html_url']}")
                break

    if not run_id:
        print("[warn] 没查到 run，去仓库 Actions 页面看")
        return 0

    # 4) 拉日志
    try:
        blob = call("GET", f"/repos/{full}/actions/runs/{run_id}/logs", raw=True)
        zf = zipfile.ZipFile(io.BytesIO(blob))
        for name in zf.namelist():
            if "Fetch snapshot" in name or "gh_snapshot" in name or "Commit" in name:
                text = zf.read(name).decode("utf-8", "replace")
                print(f"\n===== {name} =====")
                print(text[-3000:])
    except SystemExit as exc:
        print(f"[warn] 日志下载失败：{exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())