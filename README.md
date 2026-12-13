# hh-daily-snapshot

韩红爱心慈善基金会相关数据的**云端留证仓库**。每天定时抓两个源，存成 CSV 提交进仓库。

## 为什么存在

两个数据源都只暴露"当前累计值"，都没有按日明细接口：

- 官网 `totalDonate` 接口只返回本年累计 `donateAmount` 与历年累计 `overAmount`
- 帮帮公益月捐项目页只返回累计金额与累计人次

一旦漏采一天，那天的逐日金额就永久无法拆分。所以需要在云端高频留证：本仓库做天级备份，阿里云函数计算做 4 小时级主力采集（写入 OSS `hhlist-snap`）。

## 数据源

| 源 | 地址 | 字段 |
|---|---|---|
| 官网 | `https://owe-api.hhax.org/public/web/home/totalDonate` | 本年累计、历年累计、数据日 |
| 月捐 | `https://donate.bangbangwang.cn/p/calxnremov5gy0ox8gvl4019z84pwq23` | 累计金额、累计人次 |

官网接口必须带 `Referer: https://www.hhax.org/` 与 `x-domain: www.hhax.org`，缺了会返回空 `data`。

## 目录

```
snapshots/
  2026-12.csv              官网，按数据日
  monthly/2026-12.csv      月捐，按采集日
  latest.json              两源最近一次结果
tools/
  gh_snapshot.py           采集，本地与 Actions 共用
  gh_guard.py              值守，查云端是否还在出货
.github/workflows/
  daily-snapshot.yml       每天两次采集
  guard.yml                每 6 小时值守
```

## 字段

`snapshots/YYYY-MM.csv`（官网）

```
end_date,donate_amount,over_amount,over_end_date,first_captured,last_captured,seen_count
```

`snapshots/monthly/YYYY-MM.csv`（月捐）

```
data_date,cum_amount,cum_count,first_captured,last_captured,seen_count
```

同一个日期重复采到不会新增行，只会把 `last_captured` 推后、`seen_count` 加一，数值有变化时才覆盖。

## 值守

`tools/gh_guard.py` 检查三件事：

1. OSS 里最新快照是否在 3 小时内
2. 云端最新 JSON 里两个源是否都 `ok`
3. 本仓库快照是否断更超过 30 小时

任一项不达标就在本仓库开 issue，标题为 `[值守] 采集异常 YYYY-MM-DD`，同一天只开一个。

云端检查需在仓库 Secrets 里配置只读密钥 `OSS_READ_AK` / `OSS_READ_SK`；不配则跳过云端部分，只查本仓库。

## 本地手动跑

```bash
python tools/gh_snapshot.py
python tools/gh_guard.py
```

## 注意

GitHub Actions 的 `schedule` 不保证准时，实测会漂移数小时甚至跳过某次。所以这里只当天级备份，真正的 7×24 采集在阿里云函数计算，本机再按天回补。