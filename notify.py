# -*- coding: utf-8 -*-
"""
筛选结果微信推送（Server酱 Turbo 版）
读取筛选结果 JSON，通过 Server酱推送到微信。
- 未配置 SERVERCHAN_SENDKEY 环境变量时跳过（网页展示不受影响）
- 非交易日结果不推送，避免打扰
"""

import json
import os
import sys
import urllib.parse
import urllib.request


def build_desp(d):
    lines = []
    lines.append(f"**筛选时间**：{d.get('run_at', '')}")
    lines.append("")
    lines.append("**七道条件串行漏斗**")
    for s in d.get("stage_log", []):
        lines.append(f"- {s}")
    lines.append("")
    stocks = d.get("stocks", [])
    if stocks:
        lines.append(f"## 最终命中 {len(stocks)} 只")
        for s in stocks:
            zt = "、".join(s.get("zt_days", [])) or "-"
            lines.append(
                f"### {s['code']} {s['name']}（{s['market']}）\n"
                f"- 现价 {s['price']}，涨幅 {s['pct']}%\n"
                f"- 换手率 {s.get('turnover')}%，量比 {s.get('liangbi')}，"
                f"总市值 {s.get('mcap_yi')} 亿\n"
                f"- 近20日涨停：{zt}\n"
                f"- 开盘以来涨 {s.get('gain_vs_open')}%，"
                f"同期大盘 {s.get('index_gain')}%"
            )
    else:
        lines.append("**今日无同时满足全部7项条件的股票。**")
    pre = d.get("pre_final_stocks", [])
    if pre:
        lines.append("")
        lines.append("### 终评前候选（第6道筛完、等待14:40终评）")
        for s in pre:
            lines.append(
                f"- {s['code']} {s['name']}：现价{s['price']}，"
                f"涨幅{s['pct']}%，换手{s.get('turnover')}%，"
                f"量比{s.get('liangbi')}，市值{s.get('mcap_yi')}亿"
            )
    return "\n".join(lines)


def main(path):
    with open(path, encoding="utf-8") as f:
        d = json.load(f)

    if d.get("status") != "ok":
        print(f"跳过推送：{d.get('message', d.get('status'))}")
        return

    key = (os.environ.get("SERVERCHAN_SENDKEY") or "").strip()
    if not key:
        print("未配置 SERVERCHAN_SENDKEY，跳过微信推送（网页展示不受影响）")
        return

    date = (d.get("run_at") or "").split(" ")[0]
    count = d.get("count", 0)
    title = f"A股主板筛选 {date}：命中 {count} 只"
    desp = build_desp(d)

    data = urllib.parse.urlencode({"title": title, "desp": desp}).encode("utf-8")
    req = urllib.request.Request(
        f"https://sctapi.ftqq.com/{key}.send", data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    if body.get("code") == 0:
        print("微信推送成功")
    else:
        raise RuntimeError(f"Server酱返回异常: {body}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "result.json")
