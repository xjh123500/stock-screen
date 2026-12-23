# -*- coding: utf-8 -*-
"""
A股沪深主板串行筛选引擎（每日 14:30 启动，14:40 终评并输出）
=============================================================
严格按顺序串行执行 7 道条件，每一道只作用于上一道筛后的存活名单：
  1. 沪深主板市场股票（沪市 60 开头 / 深市 000、001、002、003 开头，剔除停牌）
  2. 当日涨幅在 3% ~ 5% 之间
  3. 近 20 个交易日内出现过涨停行情（日涨幅 9.9% ~ 10.1% 视为主板涨停）
  4. 量比 > 1（"量比大于1%"按量比指标惯例取 1，可用 --liangbi 调整）
  5. 换手率在 5% ~ 10% 之间
  6. 总市值在 50 亿 ~ 200 亿元之间
  7. 分时图双重条件（14:40 终评时点判定）：
     a) 自开盘至筛选时点，分时价始终位于分时均线（均价线）之上
     b) 个股同期涨幅强于对应大盘指数（沪→上证指数 000001，深→深证成指 399001）

数据源：新浪行情列表（全市场快照）+ 腾讯行情（量比/市值、日K、分时）。
纯标准库实现，自动跟随系统代理环境变量。

用法：
  python stock_screener.py                       # 立即执行全流程（测试模式）
  python stock_screener.py --hold-until 14:40    # 前6道条件立即筛，第7道等到14:40终评
  python stock_screener.py --out result.json     # 指定结果输出文件
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.request
import urllib.parse
from datetime import datetime, timedelta

WORKDIR = os.path.dirname(os.path.abspath(__file__))

# ---------------- 参数区（可按需调整） ----------------
PCT_MIN, PCT_MAX = 3.0, 5.0          # 条件2：当日涨幅区间（%）
LOOKBACK_DAYS = 20                   # 条件3：近 N 个交易日
ZT_LOW, ZT_HIGH = 9.9, 10.1          # 条件3：主板涨停判定区间（%）
LIANGBI_MIN = 1.0                    # 条件4：量比下限
HS_MIN, HS_MAX = 5.0, 10.0           # 条件5：换手率区间（%）
MCAP_MIN, MCAP_MAX = 50e8, 200e8     # 条件6：总市值区间（元）

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

MAIN_BOARD_PREFIX = ("sh60", "sz000", "sz001", "sz002", "sz003")
SECID_SH_INDEX = "sh000001"   # 上证指数
SECID_SZ_INDEX = "sz399001"   # 深证成指


def http_get(url, decode="utf-8", retries=3, timeout=15):
    last_err = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Referer": "https://finance.sina.com.cn/",
            })
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode(decode, errors="replace")
        except Exception as e:
            last_err = e
            time.sleep(0.6 * (i + 1))
    raise RuntimeError(f"请求失败: {url} -> {last_err}")


# ---------------- 数据接口 ----------------
def fetch_main_board_snapshot():
    """条件1：新浪全市场快照分页抓取，过滤出沪深主板（剔除停牌/无价）。
    返回 dict{symbol: {...}}"""
    stocks = {}
    page = 1
    while page <= 80:
        url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
               f"Market_Center.getHQNodeData?page={page}&num=100&sort=symbol&asc=1&node=hs_a")
        text = http_get(url)
        try:
            rows = json.loads(text)
        except json.JSONDecodeError:
            break
        if not rows:
            break
        for r in rows:
            sym = r.get("symbol", "")
            if not sym.startswith(MAIN_BOARD_PREFIX):
                continue
            try:
                price = float(r["trade"])
                pct = float(r["changepercent"])
            except (KeyError, ValueError, TypeError):
                continue  # 停牌/无行情
            if price <= 0:
                continue
            stocks[sym] = {
                "code": r.get("code"),
                "symbol": sym,
                "name": r.get("name"),
                "price": price,
                "pct": pct,
                "market": "SH" if sym.startswith("sh") else "SZ",
            }
        page += 1
        time.sleep(0.12)
    return stocks


def fetch_daily_klines(symbol, limit=30):
    """日K，返回 [(date, close), ...] 升序。
    主通道：新浪（不复权，涨停判定最准确）；备用：腾讯 proxy 域名（前复权）。"""
    try:
        url = ("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData?"
               f"symbol={symbol}&scale=240&ma=no&datalen={limit}")
        rows = json.loads(http_get(url, retries=2))
        return [(r["day"], float(r["close"])) for r in rows if r.get("day")]
    except Exception:
        pass
    url = (f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get?"
           f"param={symbol},day,,,{limit},qfq")
    data = json.loads(http_get(url))["data"][symbol]
    ks = data.get("qfqday") or data.get("day") or []
    return [(bar[0], float(bar[2])) for bar in ks]


def fetch_quotes_batch(symbols):
    """腾讯实时行情批量（每次<=60只），返回 dict{symbol: fields[]}。"""
    out = {}
    for i in range(0, len(symbols), 60):
        chunk = symbols[i:i + 60]
        url = "https://qt.gtimg.cn/q=" + ",".join(chunk)
        text = http_get(url, decode="gbk")
        for m in re.finditer(r'v_(\w+)="([^"]*)"', text):
            sym, fields = m.group(1), m.group(2).split("~")
            if len(fields) > 50:
                out[sym] = fields
        time.sleep(0.15)
    return out


def fetch_trends(symbol):
    """腾讯当日分时，返回 (list[(time,price,amount)], open_price) 或 None。
    每条: "0930 价 量(手) 额(元)"。均价线由累计额/累计量计算。
    主域名被限流时自动切换备用域名。"""
    urls = [
        f"https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={symbol}",
        f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/minute/query?code={symbol}",
    ]
    last_err = None
    for url in urls:
        try:
            data = json.loads(http_get(url, retries=1)).get("data", {}).get(symbol, {})
            d = data.get("data") or {}
            rows = d.get("data") or []
            points = []
            for line in rows:
                p = line.split()
                if len(p) >= 4:
                    points.append((p[0], float(p[1]), float(p[3])))  # time, price, amount
            if not points:
                return None
            open_price = points[0][1]
            return points, open_price
        except Exception as e:
            last_err = e
            continue
    raise RuntimeError(f"分时获取失败 {symbol}: {last_err}")


def minute_avg_series(points):
    """由每分钟价格/成交额计算分时均价线，返回 [(price, avg), ...]。"""
    cum_a, cum_v = 0.0, 0.0
    out = []
    for _, price, amount in points:
        vol_shares = amount / price if price > 0 else 0.0  # 本分钟成交量(股)
        cum_a += amount
        cum_v += vol_shares
        avg = cum_a / cum_v if cum_v > 0 else price
        out.append((price, avg))
    return out


def is_trading_day_today():
    """用上证指数分时数据的日期判断今天是否为交易日（覆盖法定节假日）。"""
    for url in [
        "https://web.ifzq.gtimg.cn/appstock/app/minute/query?code=sh000001",
        "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/minute/query?code=sh000001",
    ]:
        try:
            d = json.loads(http_get(url, retries=1)).get("data", {}).get("sh000001", {})
            date = (d.get("data") or {}).get("date", "")
            return date == datetime.now().strftime("%Y%m%d")
        except Exception:
            continue
    return False


def hold_until(hhmm):
    """阻塞等待到当天指定时刻（用于 14:40 终评）。"""
    target = datetime.now().replace(
        hour=int(hhmm[:2]), minute=int(hhmm[3:5]), second=0, microsecond=0)
    while datetime.now() < target:
        remain = (target - datetime.now()).total_seconds()
        print(f"[等待] 距终评时刻 {hhmm} 还有 {remain/60:.1f} 分钟 ...", flush=True)
        time.sleep(min(remain, 120))


# ---------------- 七道串行筛选 ----------------
def screen(out_path, hold=None, wait_start=None):
    log = []

    # 云端定时器有抖动，先对齐到正式启动时刻（如 14:30）再开始筛
    if wait_start:
        hold_until(wait_start)

    def log_stage(n, title, before, survivors):
        msg = f"条件{n} [{title}]：{before} 只 -> {len(survivors)} 只"
        print(msg, flush=True)
        log.append(msg)

    today = datetime.now().strftime("%Y-%m-%d")
    if datetime.now().weekday() >= 5:
        result = {"status": "non_trading_day",
                  "message": "今日为周末，跳过筛选。"}
        print(result["message"], flush=True)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        return result

    # 交易日校验（法定节假日快照数据为旧数据，必须用行情日期判断）
    if not is_trading_day_today():
        result = {"status": "non_trading_day",
                  "message": "今日为法定节假日（今日无实时行情），跳过筛选。"}
        print(result["message"], flush=True)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        return result

    # ===== 条件1：沪深主板候选池 =====
    print(f"[{datetime.now().strftime('%H:%M:%S')}] 开始抓取沪深主板快照 ...", flush=True)
    pool = fetch_main_board_snapshot()
    log_stage(1, "沪深主板候选池", len(pool), pool)
    survivors = list(pool.values())

    # ===== 条件2：涨幅 3%~5% =====
    before = len(survivors)
    survivors = [s for s in survivors if PCT_MIN <= s["pct"] <= PCT_MAX]
    log_stage(2, f"涨幅 {PCT_MIN}%~{PCT_MAX}%", before, survivors)

    # ===== 条件3：近20个交易日出现过涨停 =====
    before = len(survivors)
    passed = []
    cutoff = (datetime.now() - timedelta(days=45)).strftime("%Y-%m-%d")
    for s in survivors:
        try:
            ks = fetch_daily_klines(s["symbol"], limit=LOOKBACK_DAYS + 3)
            ks = [k for k in ks if k[0] >= cutoff][-LOOKBACK_DAYS:]
            zt_days = []
            for i in range(1, len(ks)):
                pct_day = (ks[i][1] / ks[i - 1][1] - 1) * 100
                if ZT_LOW <= pct_day <= ZT_HIGH:  # 主板涨停（无涨跌幅限制的新股大涨日不计）
                    zt_days.append(ks[i][0])
            if zt_days:
                s["zt_days"] = zt_days
                passed.append(s)
        except Exception as e:
            print(f"  [跳过] {s['symbol']} {s['name']} 日K获取失败: {e}", flush=True)
        time.sleep(0.18)
    survivors = passed
    log_stage(3, f"近{LOOKBACK_DAYS}个交易日出现过涨停", before, survivors)

    # ===== 条件4：量比 > 1（腾讯行情实时量比）=====
    before = len(survivors)
    quotes = fetch_quotes_batch([s["symbol"] for s in survivors])
    passed = []
    for s in survivors:
        f = quotes.get(s["symbol"])
        if not f:
            continue
        try:
            s["price"] = float(f[3])          # 现价
            s["pct"] = float(f[32])           # 涨跌幅%
            s["turnover"] = float(f[38])      # 换手率%
            s["mcap"] = float(f[45]) * 1e8    # 总市值(亿) -> 元（f[46]是PB，勿混用）
        except (ValueError, IndexError):
            continue
        try:
            lb = float(f[49])                 # 量比（f[50]是委差，勿混用）
        except (ValueError, IndexError):
            lb = None
        s["liangbi"] = lb
        if lb is not None and lb > LIANGBI_MIN:
            passed.append(s)
    survivors = passed
    log_stage(4, f"量比 > {LIANGBI_MIN}", before, survivors)

    # ===== 条件5：换手率 5%~10% =====
    before = len(survivors)
    survivors = [s for s in survivors
                 if s.get("turnover") is not None and HS_MIN <= s["turnover"] <= HS_MAX]
    log_stage(5, f"换手率 {HS_MIN}%~{HS_MAX}%", before, survivors)

    # ===== 条件6：总市值 50亿~200亿 =====
    before = len(survivors)
    survivors = [s for s in survivors
                 if s.get("mcap") is not None and MCAP_MIN <= s["mcap"] <= MCAP_MAX]
    log_stage(6, f"总市值 {MCAP_MIN/1e8:.0f}亿~{MCAP_MAX/1e8:.0f}亿", before, survivors)

    # 快照：终评（14:40）前等待第7道条件的候选名单
    pre_final = [dict(s) for s in survivors]

    def to_record(s):
        return {
            "code": s["code"], "name": s["name"], "symbol": s["symbol"],
            "market": s["market"],
            "price": s["price"], "pct": s["pct"],
            "turnover": s.get("turnover"), "liangbi": s.get("liangbi"),
            "mcap_yi": round(s["mcap"] / 1e8, 1) if s.get("mcap") else None,
            "zt_days": s.get("zt_days", []),
            "gain_vs_open": s.get("gain_vs_open"),
            "index_gain": s.get("index_gain"),
        }

    # ===== 条件7：分时双条件（到点终评）=====
    if hold:
        hold_until(hold)
    before = len(survivors)

    def index_gain(market):
        r = fetch_trends(SECID_SH_INDEX if market == "SH" else SECID_SZ_INDEX)
        if not r:
            return None
        pts, op = r
        if not pts or not op:
            return None
        return (pts[-1][1] / op - 1) * 100

    passed = []
    idx_cache = {}
    for s in survivors:
        try:
            r = fetch_trends(s["symbol"])
            if not r:
                continue
            pts, op = r
            # a) 自开盘起每分钟价格始终位于分时均价线之上（容忍开盘瞬间相等）
            above = all(p >= avg - 1e-6 for p, avg in minute_avg_series(pts))
            # b) 个股自开盘涨幅强于对应大盘
            stock_gain = (pts[-1][1] / op - 1) * 100
            if s["market"] not in idx_cache:
                idx_cache[s["market"]] = index_gain(s["market"])
            idx_gain = idx_cache[s["market"]]
            if above and idx_gain is not None and stock_gain > idx_gain:
                s["above_avg_all"] = True
                s["gain_vs_open"] = round(stock_gain, 2)
                s["index_gain"] = round(idx_gain, 2)
                passed.append(s)
        except Exception as e:
            print(f"  [跳过] {s['symbol']} {s['name']} 分时获取失败: {e}", flush=True)
        time.sleep(0.1)
    survivors = passed
    log_stage(7, "分时全程站上均价线 且 强于对应大盘", before, survivors)

    # ===== 输出 =====
    result = {
        "status": "ok",
        "run_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "stage_log": log,
        "count": len(survivors),
        "stocks": [to_record(s) for s in survivors],
        "pre_final_count": len(pre_final),
        "pre_final_stocks": [to_record(s) for s in pre_final],
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print("\n========== 最终命中清单 ==========", flush=True)
    if survivors:
        for s in survivors:
            print(f"{s['symbol']} {s['name']}  现价{s['price']}  涨幅{s['pct']}%  "
                  f"换手{s.get('turnover')}%  量比{s.get('liangbi')}  "
                  f"市值{s['mcap']/1e8:.1f}亿  涨停日{','.join(s.get('zt_days', []))}",
                  flush=True)
    else:
        print("（今日无同时满足全部7项条件的股票）", flush=True)
    print(f"结果已写入: {out_path}", flush=True)
    return result


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--hold-until", default=None, help="第7道条件等到 HH:MM 终评，如 14:40")
    ap.add_argument("--wait-start", default=None, help="启动前先等到 HH:MM（云端定时对齐用），如 14:30")
    ap.add_argument("--out", default=os.path.join(WORKDIR, "screener_result.json"))
    args = ap.parse_args()
    try:
        screen(args.out, hold=args.hold_until, wait_start=args.wait_start)
        sys.exit(0)
    except Exception as e:
        print(f"[错误] {e}", flush=True)
        sys.exit(1)
