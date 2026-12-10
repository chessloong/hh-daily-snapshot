# 官网累计募捐额 · 每日快照（云端备份）

这个仓库不放业务系统，只干一件事：**每天替本机去官网打一次卡**，把「累计募捐额」存成 CSV，供本机开机后回补。

## 为什么需要

官网接口 `https://owe-api.hhax.org/public/web/home/totalDonate`：

- 只返回「当前最新累计值」，**不支持按日期回溯**（`date` / `endDate` / `day` 参数均无效）；
- `endDateStr` 通常滞后 **1~2 天**，是数据日，不是采集日；
- 请求必须带 `x-domain: www.hhax.org`，缺了会返回 `{"code":0,"msg":"success","data":{}}`。

所以漏采一天，那天的逐日金额就永久不可拆分。这里的快照就是给本机留的「取证件」。

## 目录

```
.github/workflows/daily-snapshot.yml   每天两次定时采集（UTC 02:10 / 14:10 = 北京 10:10 / 22:10）
tools/gh_snapshot.py                   采集脚本，纯标准库
snapshots/YYYY-MM.csv                  按数据日归档的快照
snapshots/latest.json                  最近一次采集结果
```

CSV 字段：`end_date, donate_amount, over_amount, over_end_date, first_captured, last_captured, seen_count`

- `end_date`：官网 `endDateStr`，数据日
- `donate_amount`：本年累计（元）
- `over_amount`：历年累计（元）
- `first_captured` / `last_captured`：首次/最后抓到的时刻（+08:00）
- `seen_count`：该数据日被采到几次（>1 属正常双保险）

## 本机回补

```powershell
py -X utf8 sync_snapshot.py --repo <owner>/<repo>   # 从本仓库拉 CSV 并补库
py -X utf8 sync_snapshot.py --repo <owner>/<repo> --dry-run
```

规则：只做累计差分，**不插值、不均摊**。跨多天时差额整体落在后一个数据日，`note` 写 `gap A~B 共N天并入本日`，报表端可识别。

## 手动验证

仓库 Actions 页面 → `daily-total-snapshot` → Run workflow。跑完看 job summary 里的数据日与金额。