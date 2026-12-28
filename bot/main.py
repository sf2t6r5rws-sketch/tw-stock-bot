"""
台股盤後分析機器人
- 依投資計畫書檢查持股（回撤分級、停損/目標價、配置上限、主動部位虧損）
- 掃描上市櫃股票，找出符合條件的候選名單
- 結果傳到 Telegram，並把紀錄存在 state/ 與 reports/

平常不需要改這個檔案，所有設定都在 config.yaml。
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.yaml"
STATE_PATH = ROOT / "state" / "state.json"
NAV_HISTORY_PATH = ROOT / "state" / "nav_history.csv"
REPORT_PATH = ROOT / "reports" / "latest.md"
TZ = ZoneInfo("Asia/Taipei")

TWSE_DAY_ALL = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TWSE_PE_ALL = "https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL"
TWSE_DAY_RWD = "https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY_ALL?response=json"
LAST_RUN_HOUR = 21   # 台灣時間這個整點之後的執行，視為當天最後一次
MARKET_DONE = (14, 30)  # 台灣時間這之後才算「今天已收盤、資料完整」
DATA_CUTOFF: date | None = None  # 收盤前執行時，只用到這一天（含）為止的資料，避免盤中價格混進日報
TPEX_DAY_ALL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
TPEX_PE_ALL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis"
TWSE_MONTH_REV = "https://openapi.twse.com.tw/v1/opendata/t187ap05_L"   # 上市公司每月營收
TWSE_QTR_EPS = "https://openapi.twse.com.tw/v1/opendata/t187ap14_L"     # 上市公司每季 EPS
TPEX_MONTH_REV = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O"
TPEX_QTR_EPS = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap14_O"
# 財報公布期限（月, 日, 說明）
REPORT_DEADLINES = [(3, 31, "去年第四季與全年財報"), (5, 15, "第一季財報"), (8, 14, "第二季財報"), (11, 14, "第三季財報")]

WARNINGS: list[str] = []


# ---------------------------------------------------------------- 工具函式

def to_float(v) -> float:
    if v is None:
        return math.nan
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).replace(",", "").strip()
    if s in ("", "-", "--", "---", "N/A", "NaN"):
        return math.nan
    try:
        return float(s)
    except ValueError:
        return math.nan


def roc_to_date(s) -> date | None:
    """'1151120' 或 '115/11/20' -> date(2026, 11, 20)"""
    if s is None:
        return None
    digits = re.sub(r"\D", "", str(s))
    if len(digits) == 7:
        y, m, d = int(digits[:3]) + 1911, int(digits[3:5]), int(digits[5:7])
    elif len(digits) == 8:
        y, m, d = int(digits[:4]), int(digits[4:6]), int(digits[6:8])
    else:
        return None
    try:
        return date(y, m, d)
    except ValueError:
        return None


def pick(rec: dict, keys: list[str]):
    for k in keys:
        if k in rec and rec[k] not in (None, ""):
            return rec[k]
    return None


def fetch_json(url: str, tries: int = 3):
    last = None
    for i in range(tries):
        try:
            r = requests.get(url, timeout=60, headers={"User-Agent": "Mozilla/5.0"})
            r.raise_for_status()
            return r.json()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(3 * (i + 1))
    raise RuntimeError(f"無法取得 {url}：{last}")


def pct(x: float, digits: int = 1) -> str:
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "-"
    return f"{x:+.{digits}f}%"


def money(x: float) -> str:
    return f"{x:,.0f}"


def num(x: float, digits: int = 2) -> str:
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "-"
    return f"{x:,.{digits}f}"


# ---------------------------------------------------------------- 市場資料

def load_twse() -> pd.DataFrame:
    day = fetch_json(TWSE_DAY_ALL)
    pe = fetch_json(TWSE_PE_ALL)
    rows = []
    for r in day:
        rows.append({
            "code": str(r.get("Code", "")).strip(),
            "name": str(r.get("Name", "")).strip(),
            "market": "TW",
            "close": to_float(r.get("ClosingPrice")),
            "volume": to_float(r.get("TradeVolume")),
            "date": roc_to_date(r.get("Date")),
        })
    df = pd.DataFrame(rows)
    pe_rows = [{
        "code": str(r.get("Code", "")).strip(),
        "pe": to_float(r.get("PEratio")),
        "yield": to_float(r.get("DividendYield")),
        "pb": to_float(r.get("PBratio")),
        "pe_date": roc_to_date(r.get("Date")),
    } for r in pe]
    pe_df = pd.DataFrame(pe_rows)
    return df.merge(pe_df, on="code", how="left")


def load_tpex() -> pd.DataFrame:
    day = fetch_json(TPEX_DAY_ALL)
    pe = fetch_json(TPEX_PE_ALL)
    rows = []
    for r in day:
        rows.append({
            "code": str(pick(r, ["SecuritiesCompanyCode", "Code", "代號"]) or "").strip(),
            "name": str(pick(r, ["CompanyName", "Name", "名稱"]) or "").strip(),
            "market": "TWO",
            "close": to_float(pick(r, ["Close", "ClosingPrice", "收盤"])),
            "volume": to_float(pick(r, ["TradingShares", "TradeVolume", "Volume", "成交股數"])),
            "date": roc_to_date(pick(r, ["Date", "日期"])),
        })
    df = pd.DataFrame(rows)
    pe_rows = [{
        "code": str(pick(r, ["SecuritiesCompanyCode", "Code", "代號"]) or "").strip(),
        "pe": to_float(pick(r, ["PriceEarningRatio", "PEratio", "本益比"])),
        "yield": to_float(pick(r, ["YieldRatio", "DividendYield", "殖利率"])),
        "pb": to_float(pick(r, ["PriceBookRatio", "PBratio", "股價淨值比"])),
        "pe_date": roc_to_date(pick(r, ["Date", "日期"])),
    } for r in pe]
    pe_df = pd.DataFrame(pe_rows)
    if df.empty or df["code"].eq("").all():
        raise RuntimeError("櫃買資料格式無法辨識")
    return df.merge(pe_df, on="code", how="left")


def load_market(include_otc: bool) -> pd.DataFrame:
    frames = [load_twse()]
    if include_otc:
        try:
            frames.append(load_tpex())
        except Exception as e:  # noqa: BLE001
            WARNINGS.append(f"上櫃資料抓取失敗，今天只掃描上市股票（{e}）")
    df = pd.concat(frames, ignore_index=True)
    df = df[df["code"] != ""].drop_duplicates("code", keep="first")
    return df.set_index("code")


def load_history(tickers: dict[str, str], period: str = "9mo") -> dict[str, pd.DataFrame]:
    """tickers: {代號: 'TW' 或 'TWO'} -> {代號: DataFrame(Close, Volume)}"""
    if not tickers:
        return {}
    import yfinance as yf

    symbols = {f"{c}.{m}": c for c, m in tickers.items()}
    out: dict[str, pd.DataFrame] = {}
    chunk = list(symbols.keys())
    for i in range(0, len(chunk), 80):
        part = chunk[i:i + 80]
        try:
            data = yf.download(part, period=period, interval="1d", group_by="ticker",
                               auto_adjust=False, threads=True, progress=False)
        except Exception as e:  # noqa: BLE001
            WARNINGS.append(f"歷史股價抓取失敗：{e}")
            continue
        for sym in part:
            try:
                sub = data[sym] if isinstance(data.columns, pd.MultiIndex) else data
                cols = [c for c in ("Close", "Volume", "High", "Low") if c in sub.columns]
                sub = sub[cols].dropna(subset=["Close"])
                if DATA_CUTOFF is not None:
                    sub = sub[[pd.Timestamp(x).date() <= DATA_CUTOFF for x in sub.index]]
                if len(sub) > 0:
                    out[symbols[sym]] = sub
            except Exception:  # noqa: BLE001
                continue
        time.sleep(1)
    return out


US_CACHE: dict[str, float] = {}


def us_quote(symbol: str) -> float | None:
    """美股收盤價（美元），或 TWD=X 匯率"""
    if symbol in US_CACHE:
        return US_CACHE[symbol]
    try:
        import yfinance as yf
        d = yf.download(symbol, period="10d", interval="1d", auto_adjust=False, progress=False)
        c = d["Close"]
        if isinstance(c, pd.DataFrame):
            c = c.iloc[:, 0]
        c = c.dropna()
        val = float(c.iloc[-1]) if len(c) else None
    except Exception:  # noqa: BLE001
        val = None
    US_CACHE[symbol] = val
    return val


def load_twse_today() -> tuple[date | None, pd.DataFrame]:
    """證交所網站版的全部上市收盤（通常收盤後就更新，比 OpenAPI 快）"""
    try:
        j = fetch_json(TWSE_DAY_RWD, tries=2)
        if str(j.get("stat", "")).upper() != "OK":
            return None, pd.DataFrame()
        d = datetime.strptime(str(j["date"]), "%Y%m%d").date()
        fields = [str(f) for f in j.get("fields", [])]
        ic, iclose, ivol = fields.index("證券代號"), fields.index("收盤價"), fields.index("成交股數")
        rows = [{"code": str(r[ic]).strip(), "close": to_float(r[iclose]), "volume": to_float(r[ivol])}
                for r in j.get("data", [])]
        return d, pd.DataFrame(rows).set_index("code")
    except Exception as e:  # noqa: BLE001
        print(f"證交所當日資料抓取失敗：{e}")
        return None, pd.DataFrame()


def yahoo_trade_date() -> date | None:
    """用加權指數在 Yahoo 的最新一根日 K 判斷最新交易日（失敗會重試）"""
    import yfinance as yf
    for i in range(3):
        try:
            d = yf.download("^TWII", period="10d", interval="1d", progress=False, auto_adjust=False)
            days = [pd.Timestamp(x).date() for x in d.index]
            if DATA_CUTOFF:
                days = [x for x in days if x <= DATA_CUTOFF]
            if days:
                return days[-1]
        except Exception as e:  # noqa: BLE001
            print(f"Yahoo 交易日資料抓取失敗（第 {i + 1} 次）：{e}")
        time.sleep(10 * (i + 1))
    return None


# ---------------------------------------------------------------- 狀態

def load_state() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def append_nav_history(row: dict) -> None:
    NAV_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    if NAV_HISTORY_PATH.exists():
        hist = pd.read_csv(NAV_HISTORY_PATH, dtype={"date": str})
        hist = hist[hist["date"] != row["date"]]
        hist = pd.concat([hist, pd.DataFrame([row])], ignore_index=True)
    else:
        hist = pd.DataFrame([row])
    hist.sort_values("date").to_csv(NAV_HISTORY_PATH, index=False)


# ---------------------------------------------------------------- 持股檢查

def flow_key(f: dict) -> str:
    return f"{f.get('date')}|{f.get('amount')}|{f.get('note', '')}"


def check_portfolio(cfg: dict, market: pd.DataFrame, trade_date: date, state: dict) -> dict:
    rules = cfg.get("rules", {}) or {}
    holdings = cfg.get("holdings", []) or []
    cash = float(cfg.get("cash", 0) or 0)

    alerts: list[str] = []
    lines: list[str] = []

    # 缺價格的持股改用歷史股價補
    missing = {str(h["code"]): "TW" for h in holdings
               if str(h["code"]) not in market.index and str(h.get("market", "")).upper() != "US"
               and float(h.get("shares", 0) or 0) > 0}
    extra_hist = {}
    if missing:
        extra_hist = load_history({c: "TW" for c in missing}, period="1mo")
        still = [c for c in missing if c not in extra_hist]
        if still:
            extra_hist.update(load_history({c: "TWO" for c in still}, period="1mo"))

    items = []
    for h in holdings:
        code = str(h["code"]).strip()
        shares = float(h.get("shares", 0) or 0)
        cost = float(h.get("cost", 0) or 0)
        kind = str(h.get("type", "core")).lower()
        is_us = str(h.get("market", "")).upper() == "US"
        fx = 1.0
        if is_us:
            # 美股：成本與股價用美元，市值換成台幣
            fx = us_quote("TWD=X") or float(h.get("fx_fallback", 32) or 32)
            usd = us_quote(code)
            if usd is None:
                if shares > 0:
                    WARNINGS.append(f"找不到 {code} 的美股收盤價，暫以成本計算")
                usd = cost
            price = usd
            name = h.get("name") or code
        elif code in market.index and not math.isnan(market.at[code, "close"]):
            price = float(market.at[code, "close"])
            name = h.get("name") or market.at[code, "name"]
        elif code in extra_hist:
            price = float(extra_hist[code]["Close"].iloc[-1])
            name = h.get("name") or code
        else:
            if shares > 0:
                WARNINGS.append(f"找不到 {code} 的收盤價，暫以成本計算")
            price = cost
            name = h.get("name") or code
        plan_cost = float(h.get("plan_cost") or cost)  # 納入計畫時的價格；計畫規則用它計算
        items.append({
            "code": code, "name": name, "shares": shares, "cost": cost, "type": kind,
            "price": price, "mv": shares * price * fx, "cost_total": shares * plan_cost * fx,
            "stop_loss": h.get("stop_loss"), "target": h.get("target"),
            "plan_cost": plan_cost, "group": h.get("group"), "us": is_us,
        })

    # 美元現金（防禦）：以當日美元兌台幣匯率換算市值
    usd = cfg.get("usd_cash") or {}
    usd_amt = float(usd.get("amount", 0) or 0)
    if usd_amt > 0:
        rate_in = float(usd.get("rate", 0) or 0)
        fx_now = us_quote("TWD=X") or rate_in or 32.0
        items.append({
            "code": "USD", "name": usd.get("name") or "美元現金", "shares": usd_amt, "cost": rate_in,
            "type": "defense", "price": fx_now, "mv": usd_amt * fx_now, "cost_total": usd_amt * rate_in,
            "stop_loss": None, "target": None, "plan_cost": rate_in, "group": "usd", "us": False,
            "fx_cash": True,
        })

    total = sum(i["mv"] for i in items) + cash
    core_mv = sum(i["mv"] for i in items if i["type"] == "core")
    defense_mv = sum(i["mv"] for i in items if i["type"] == "defense")
    active_mv = sum(i["mv"] for i in items if i["type"] == "active")
    active_cost = sum(i["cost_total"] for i in items if i["type"] == "active")

    # 個股停損 / 目標價 / 佔比
    single_max = float(rules.get("single_stock_max_pct", 10))
    for i in items:
        gain = (i["price"] / i["cost"] - 1) * 100 if i["cost"] else math.nan
        weight = i["mv"] / total * 100 if total else 0
        tag = {"active": "主動", "defense": "防禦"}.get(i["type"], "核心")
        unit = " 美元" if i["us"] else ""
        if i["shares"] <= 0:
            lines.append(f"{i['code']} {i['name']}（{tag}）尚未買進")
            continue
        if i.get("fx_cash"):
            lines.append(f"{i['name']}（{tag}）USD {i['shares']:,.2f}，匯率 {i['price']:.3f}（換入 {i['cost']:.3f}），匯差 {pct(gain)}，佔 {weight:.1f}%")
            continue
        lines.append(f"{i['code']} {i['name']}（{tag}）收 {num(i['price'])}{unit}，損益 {pct(gain)}，佔 {weight:.1f}%")
        if i["stop_loss"] is not None and i["price"] <= float(i["stop_loss"]):
            alerts.append(f"🚨 {i['code']} {i['name']} 收 {num(i['price'])}，已跌破停損價 {num(float(i['stop_loss']))}")
        if i["type"] == "active" and weight > single_max:
            alerts.append(f"⚠️ {i['code']} {i['name']} 佔總資產 {weight:.1f}%，超過單一個股上限 {single_max:.0f}%")

    # 配置
    active_pct = active_mv / total * 100 if total else 0
    core_pct = core_mv / total * 100 if total else 0
    cash_pct = cash / total * 100 if total else 0
    defense_pct = defense_mv / total * 100 if total else 0
    active_max = float(rules.get("active_max_pct", 20))
    if active_pct > active_max:
        alerts.append(f"⚠️ 主動部位佔 {active_pct:.1f}%，超過上限 {active_max:.0f}%，暫停新開倉")

    active_gain = (active_mv / active_cost - 1) * 100 if active_cost else math.nan
    active_loss_alert = float(rules.get("active_loss_alert_pct", 20))
    if active_cost and active_gain <= -active_loss_alert:
        alerts.append(f"🚨 主動部位自納入計畫起虧損 {active_gain:.1f}%，達 {active_loss_alert:.0f}% 停損線：暫停新開倉，完成書面檢討後才能恢復")

    # 淨值與回撤（排除追加/提領資金）
    key = trade_date.isoformat()
    base = state.get("base") if state.get("last_date") == key else None
    s = dict(base) if base else {k: v for k, v in state.items() if k != "base"}
    snapshot_before = json.loads(json.dumps(s))

    flows = cfg.get("cash_flows", []) or []
    applied = set(s.get("applied_flows", []))
    pending = 0.0
    for f in flows:
        k = flow_key(f)
        fd = f.get("date")
        fd = fd if isinstance(fd, date) else roc_to_date(fd)
        # 用「今天」判斷：資金進出記錄的日期可能比最新交易資料還新（例如假日或盤前記帳）
        cutoff = max(trade_date, datetime.now(TZ).date())
        if k not in applied and fd is not None and fd <= cutoff:
            pending += float(f.get("amount", 0) or 0)
            applied.add(k)

    if not s.get("units"):
        units = total / 100 if total > 0 else 1.0
        peak = 100.0
    else:
        units = float(s["units"])
        nav_pre = (total - pending) / units if units else 100.0
        if pending and nav_pre > 0:
            units += pending / nav_pre
        peak = float(s.get("peak_nav", 100.0))

    nav = total / units if units else 100.0
    if nav > peak:
        peak = nav
    dd = (peak - nav) / peak * 100 if peak else 0.0

    l1 = float(rules.get("drawdown_level1", 10))
    l2 = float(rules.get("drawdown_level2", 20))
    level = 2 if dd >= l2 else 1 if dd >= l1 else 0
    alert_state = s.get("alert", {"level": 0, "dd": 0.0})
    if dd <= 0.0001:
        alert_state = {"level": 0, "dd": 0.0}
    if level > alert_state.get("level", 0):
        if level == 1:
            alerts.append(f"🟠 第一級回撤警戒：組合從高點回落 {dd:.1f}%。核心定期投入照常，主動部位暫停新開倉，7 天內查明原因並記錄")
        else:
            alerts.append(f"🔴 第二級回撤警戒：組合從高點回落 {dd:.1f}%。核心定期投入照常，14 天內完成完整審查並記錄")
        alert_state = {"level": level, "dd": dd}
    elif level >= 1 and dd >= float(alert_state.get("dd", 0)) + 10:
        alerts.append(f"🔴 回撤再擴大到 {dd:.1f}%，請重新執行風險檢查")
        alert_state = {"level": level, "dd": dd}

    # 目標價＝重新審核點：第一次到達時提醒一次；跌回目標價以下後重置
    target_hit = dict(s.get("target_hit") or {})
    for i in items:
        if i["target"] is None or i["shares"] <= 0:
            target_hit.pop(i["code"], None)
            continue
        t = float(i["target"])
        if i["price"] >= t:
            if target_hit.get(i["code"]) != t:
                alerts.append(f"🎯 {i['code']} {i['name']} 收 {num(i['price'])}，已到審核點 {num(t)}：拆解上漲原因（本業預期 vs 倍數）、判斷是否合理，再決定賣一部分、全部或續抱，並寫審核紀錄")
                target_hit[i["code"]] = t
        else:
            target_hit.pop(i["code"], None)

    new_state = {
        "units": units,
        "peak_nav": peak,
        "applied_flows": sorted(applied),
        "alert": alert_state,
        "last_date": key,
        "base": snapshot_before,
        "target_hit": target_hit,
    }

    append_nav_history({
        "date": key, "total_value": round(total, 0), "nav": round(nav, 4),
        "drawdown_pct": round(dd, 2), "core_pct": round(core_pct, 1),
        "active_pct": round(active_pct, 1), "cash_pct": round(cash_pct, 1),
        "net_flow": pending,
    })

    summary = [
        f"總值 {money(total)} 元（現金 {money(cash)}）",
        f"淨值 {nav:.2f}，距高點回撤 {dd:.1f}%（警戒 {l1:.0f}% / {l2:.0f}%）",
        f"核心 {core_pct:.0f}%｜防禦 {defense_pct:.0f}%｜主動 {active_pct:.0f}%｜現金 {cash_pct:.0f}%",
    ]
    if active_cost:
        summary.append(f"主動部位（自納入計畫起）{pct(active_gain)}")

    return {"alerts": alerts, "summary": summary, "lines": lines, "state": new_state,
            "held": {i["code"] for i in items}, "items": items, "total": total}


# ---------------------------------------------------------------- 核心配置（計畫書第二章）

GROUP_NAMES = {"tw_large": "台股大盤", "us_large": "美股大盤", "financial": "金融",
               "bond": "短天期美債", "usd": "美元現金", "cash": "台幣現金", "active": "主動"}


def check_allocation(cfg: dict, port: dict, trade_date: date) -> dict:
    al = cfg.get("allocation") or {}
    targets = al.get("targets") or {}
    if not targets:
        return {"alerts": [], "lines": []}
    total = port["total"]
    cash = float(cfg.get("cash", 0) or 0)
    band = float(al.get("core_band_pct", 10))
    start = al.get("rebalance_from")
    start = start if isinstance(start, date) else (date.fromisoformat(str(start)) if start else None)

    mv: dict[str, float] = {}
    for i in port["items"]:
        g = "active" if i["type"] == "active" else (i.get("group") or "other")
        mv[g] = mv.get(g, 0) + i["mv"]
    mv["cash"] = mv.get("cash", 0) + cash

    lines = []
    core_groups = [g for g in targets if g not in ("bond", "usd", "cash", "active")]
    core_target = sum(float(targets[g]) for g in core_groups)
    core_now = sum(mv.get(g, 0) for g in core_groups)
    goal = total * core_target / 100
    lines.append(f"核心建置進度 {money(core_now)} / {money(goal)} 元（{core_now / goal * 100 if goal else 0:.0f}%）")
    for g, t in targets.items():
        now = mv.get(g, 0) / total * 100 if total else 0
        lines.append(f"{GROUP_NAMES.get(g, g)}：{now:.1f}%（目標 {'≤ ' if g == 'active' else ''}{float(t):g}%）")

    alerts = []
    # 賣出/停扣條件：核心內部比例偏離目標超過 band 個百分點（建置期結束後才檢查）
    if core_now > 0 and core_target > 0:
        inner = []
        for g in core_groups:
            share = mv.get(g, 0) / core_now * 100
            want = float(targets[g]) / core_target * 100
            inner.append(f"{GROUP_NAMES.get(g, g)} {share:.0f}%（目標 {want:.0f}%）")
            if start and trade_date >= start and abs(share - want) > band:
                act = "停扣或賣出多出部分" if share > want else "加碼補足"
                alerts.append(f"⚖️ 核心中 {GROUP_NAMES.get(g, g)} 佔 {share:.0f}%，偏離目標 {want:.0f}% 超過 {band:g} 個百分點：{act}")
        lines.append("核心內部：" + "｜".join(inner))
        if start and trade_date < start:
            lines.append(f"（建置期中，{start.isoformat()} 起才檢查偏離）")
    return {"alerts": alerts, "lines": lines}


# ---------------------------------------------------------------- 停損檢查（計畫書第五章四步驟）

def is_last_trading_day(cfg: dict, d: date, check_day: int = 4) -> bool:
    """d 是不是該週最後一個檢查日：從 d 的隔天到 check_day（預設週五）全部休市就算"""
    if d.weekday() > check_day:
        return False
    closed = {str(x)[:10] for x in (cfg.get("market_holidays") or [])}
    rest = [d + timedelta(days=n) for n in range(1, check_day - d.weekday() + 1)]
    return all(x.isoformat() in closed for x in rest)


def weekly_check_due(cfg: dict, state: dict, trade_date: date) -> bool:
    """每週停損檢查：該週最後一個交易日做；上週漏做（臨時休市、程式沒跑）就在下一個交易日補做"""
    day = int((cfg.get("rules") or {}).get("trail_check_weekday", 4))
    if is_last_trading_day(cfg, trade_date, day):
        return True
    done, last = state.get("trail_checked"), state.get("last_sent")
    if not done or not last:
        return False
    last_d = date.fromisoformat(str(last)[:10])
    return last_d.isocalendar()[:2] < trade_date.isocalendar()[:2] and \
        date.fromisoformat(str(done)[:10]).isocalendar()[:2] < last_d.isocalendar()[:2]


def check_stops(cfg: dict, port: dict, market: pd.DataFrame, trade_date: date | None = None,
                weekly: bool = False) -> dict:
    """1. 停損虧損 ≤ 總資產 risk%  2. 停損距離 ≥ 日波動 × k  3. 停損在近期低點下方
    4. 1 與 2 衝突時減少股數，不把停損拉近"""
    rules = cfg.get("rules", {}) or {}
    risk_pct = float(rules.get("stop_risk_pct", 1))
    k = float(rules.get("stop_vol_multiple", 2))
    buf = float(rules.get("stop_low_buffer_pct", 1)) / 100
    look = int(rules.get("stop_lookback_days", 20))
    trail_min = float(rules.get("trail_min_raise_pct", 1)) / 100

    actives = [i for i in port["items"] if i["type"] == "active"]
    if not actives:
        return {"alerts": [], "lines": []}
    total = port["total"]
    budget = total * risk_pct / 100
    hist = get_history({i["code"]: (market.at[i["code"], "market"] if i["code"] in market.index else "TW")
                        for i in actives})

    alerts: list[str] = []
    lines = [f"風險預算：總資產 {risk_pct:g}% ＝ {money(budget)} 元｜停損距離至少日波動 × {k:g}"]
    for i in actives:
        label = f"{i['code']} {i['name']}"
        h = hist.get(i["code"])
        vol = low = None
        if h is not None and len(h) > look:
            h = h.tail(look + 1)
            prev = h["Close"].shift(1)
            if {"High", "Low"} <= set(h.columns):
                hi = pd.concat([h["High"], prev], axis=1).max(axis=1)
                lo = pd.concat([h["Low"], prev], axis=1).min(axis=1)
                tr = ((hi - lo) / prev).dropna()
                low = float(h["Low"].tail(look).min())
            else:
                tr = (h["Close"].pct_change().abs()).dropna()
                low = float(h["Close"].tail(look).min())
            vol = float(tr.mean()) if len(tr) else None

        base = i["plan_cost"] or i["cost"]
        vol_stop = base * (1 - k * vol) if vol else None
        low_stop = low * (1 - buf) if low else None
        cands = [x for x in (vol_stop, low_stop) if x]
        suggest = min(cands) if cands else None

        set_stop = float(i["stop_loss"]) if i["stop_loss"] is not None else None
        stop = set_stop if set_stop is not None else suggest
        vol_txt = f"日波動約 {vol*100:.1f}%" if vol else "日波動無資料"
        low_txt = f"{look} 日低點 {num(low)}" if low else "近期低點無資料"

        if stop is None:
            lines.append(f"{label}：資料不足，無法計算停損")
            continue

        per_share = i["cost"] - stop
        loss = per_share * i["shares"]
        loss_pct = loss / total * 100 if total else 0
        max_sh = int(budget // per_share) if per_share > 0 else None
        ok = loss <= budget

        if set_stop is None:
            head = f"{label}：停損未設定，建議 {num(suggest)}"
            alerts.append(f"⚠️ {label} 尚未設定停損：依規則建議 {num(suggest)}（{vol_txt}、{low_txt}），決定後填入 config.yaml")
        else:
            head = f"{label}：停損 {num(set_stop)}" + (f"（規則建議 {num(suggest)}）" if suggest else "")
        lines.append(f"{head}｜觸停損虧 {money(loss)} 元（{loss_pct:.2f}%）{'✅' if ok else '❌'}")
        lines.append(f"　{vol_txt}｜{low_txt}｜預算內最多 {max_sh if max_sh is not None else '—'} 股（持有 {i['shares']:g}）")

        if not ok and max_sh is not None:
            alerts.append(f"⚠️ {label} 觸停損會虧 {money(loss)} 元，超過風險預算 {money(budget)}：減到 {max_sh} 股以下，不要把停損拉近")
        # 每週檢查：停損只升不降（用現價重算，高於原停損才提醒）
        if weekly and set_stop is not None and vol and low:
            trail = min(i["price"] * (1 - k * vol), low * (1 - buf))
            if trail > set_stop * (1 + trail_min):
                lines.append(f"　📈 每週上移檢查：可上移至 {num(trail)}")
                alerts.append(f"📈 {label} 停損可上移：{num(set_stop)} → {num(trail)}（只升不降；確認後更新 config 的 stop_loss）")
            else:
                lines.append("　每週上移檢查：維持原停損")
        if set_stop is not None:
            notes = []
            if vol_stop and set_stop > vol_stop:
                notes.append(f"距離小於 {k:g} 倍日波動（至少要在 {num(vol_stop)} 以下）")
            if low and set_stop >= low:
                notes.append(f"沒有在近期低點 {num(low)} 下方")
            if notes:
                lines.append("　提醒：停損" + "、".join(notes) + "，容易被正常波動洗出場")
    return {"alerts": alerts, "lines": lines}


# ---------------------------------------------------------------- 營收與財報公布

def _field(rec: dict, *parts: str):
    """找欄位名稱同時包含所有關鍵字的值（欄位名稱偶有變動，用關鍵字比對比較穩）"""
    for k, v in rec.items():
        if all(p in str(k) for p in parts):
            return v
    return None


def check_disclosures(cfg: dict, state: dict, today: date) -> dict:
    """持股（含觀察清單）公布新的月營收或季財報時列出；並在財報期限前一週提醒"""
    codes: dict[str, str] = {}
    for h in cfg.get("holdings") or []:
        if str(h.get("market", "")).upper() != "US" and float(h.get("shares", 0) or 0) > 0:
            codes[str(h["code"]).strip()] = h.get("name") or ""
    for w in cfg.get("watchlist") or []:
        c = str(w.get("code", "")).strip()
        if c:
            codes.setdefault(c, "")
    seen = dict(state.get("disclosures") or {})
    lines: list[str] = []
    alerts: list[str] = []
    if not codes:
        return {"lines": lines, "alerts": alerts, "seen": seen}

    def rows(urls):
        out = []
        for u in urls:
            try:
                out += fetch_json(u, tries=2) or []
            except Exception as e:  # noqa: BLE001
                print(f"公告資料抓取失敗：{u}：{e}")
        return out

    # 月營收
    for r in rows([TWSE_MONTH_REV, TPEX_MONTH_REV]):
        code = str(_field(r, "公司代號") or "").strip()
        if code not in codes:
            continue
        ym = str(_field(r, "資料年月") or "").strip()
        if not ym or seen.get(f"rev:{code}") == ym:
            continue
        seen[f"rev:{code}"] = ym
        name = codes[code] or str(_field(r, "公司名稱") or "")
        rev = to_float(_field(r, "當月營收"))
        mom = to_float(_field(r, "上月比較", "%"))
        yoy = to_float(_field(r, "去年同月", "%"))
        cum = to_float(_field(r, "前期比較", "%"))
        month = int(ym[-2:]) if ym[-2:].isdigit() else ym
        amount = f"{rev / 1e5:,.2f} 億" if not math.isnan(rev) else "-"   # 單位：千元
        lines.append(f"📢 {code} {name} {month} 月營收 {amount}｜月增 {pct(mom)}｜年增 {pct(yoy)}｜今年累計 {pct(cum)}")
        if not math.isnan(yoy) and yoy < 0:
            alerts.append(f"⚠️ {code} {name} {month} 月營收比去年同月減少 {abs(yoy):.1f}%：對照「我錯了的條件」檢查")

    # 季財報 EPS
    for r in rows([TWSE_QTR_EPS, TPEX_QTR_EPS]):
        code = str(_field(r, "公司代號") or "").strip()
        if code not in codes:
            continue
        y, q = str(_field(r, "年度") or "").strip(), str(_field(r, "季別") or "").strip()
        key = f"{y}Q{q}"
        if not y or seen.get(f"eps:{code}") == key:
            continue
        seen[f"eps:{code}"] = key
        name = codes[code] or str(_field(r, "公司名稱") or "")
        eps = to_float(_field(r, "每股盈餘"))
        yy = int(y) + 1911 if y.isdigit() and int(y) < 1911 else y
        lines.append(f"📢 {code} {name} {yy} 年第 {q} 季財報公布：基本每股盈餘 {num(eps)} 元（年初至今累計）——記得看毛利率與營益率")

    # 財報期限前一週提醒
    for m, d, label in REPORT_DEADLINES:
        try:
            due = date(today.year, m, d)
        except ValueError:
            continue
        left = (due - today).days
        if 0 <= left <= 7 and seen.get("deadline") != due.isoformat():
            seen["deadline"] = due.isoformat()
            lines.append(f"🗓️ {due.month}/{due.day} 前公司要公布{label}：留意持股公告與法說會")
    if 1 <= today.day <= 10 and seen.get("rev_month") != f"{today.year}-{today.month}":
        seen["rev_month"] = f"{today.year}-{today.month}"
        lines.append(f"🗓️ 本月 10 日前公布上月營收，公布後會列在這裡")
    return {"lines": lines, "alerts": alerts, "seen": seen}


# ---------------------------------------------------------------- 觀察清單

def check_watchlist(cfg: dict, market: pd.DataFrame) -> list[str]:
    hits = []
    for w in cfg.get("watchlist", []) or []:
        code = str(w.get("code", "")).strip()
        if code not in market.index:
            continue
        price = market.at[code, "close"]
        name = market.at[code, "name"]
        below = w.get("buy_below")
        if below is not None and not math.isnan(price) and price <= float(below):
            note = f"（{w['note']}）" if w.get("note") else ""
            hits.append(f"👀 {code} {name} 收 {num(price)}，已到觀察價 {num(float(below))}{note}")
    return hits


# ---------------------------------------------------------------- 全市場掃描

HIST_CACHE: dict[str, pd.DataFrame] = {}


def get_history(tickers: dict[str, str]) -> dict[str, pd.DataFrame]:
    """有快取的歷史股價，兩份名單共用，避免重複下載"""
    need = {c: m for c, m in tickers.items() if c not in HIST_CACHE}
    if need:
        HIST_CACHE.update(load_history(need))
    return {c: HIST_CACHE[c] for c in tickers if c in HIST_CACHE}


def base_universe(sc: dict, market: pd.DataFrame) -> pd.DataFrame:
    df = market.copy()
    df = df[~df["close"].isna()]

    pattern = r"^[0-9A-Z]{4,6}$" if sc.get("include_etf", False) else r"^[1-9]\d{3}$"
    df = df[df.index.to_series().str.match(pattern)]

    prefixes = [str(p) for p in (sc.get("code_prefixes") or [])]
    if prefixes:
        df = df[df.index.to_series().apply(lambda c: any(c.startswith(p) for p in prefixes))]
    excl = {str(c) for c in (sc.get("exclude") or [])}
    df = df[~df.index.isin(excl)]

    df = df[(df["close"] >= float(sc.get("min_price", 0))) & (df["close"] <= float(sc.get("max_price", 1e9)))]
    df = df[df["volume"] >= float(sc.get("min_volume_lots_today", 0)) * 1000]
    return df


def scan_market(cfg: dict, market: pd.DataFrame, held: set[str]) -> dict:
    sc = cfg.get("scan", {}) or {}
    df = base_universe(sc, market)

    if sc.get("pe_max") is not None:
        df = df[(df["pe"] > 0) & (df["pe"] <= float(sc["pe_max"]))]
    if sc.get("yield_min") is not None:
        df = df[df["yield"] >= float(sc["yield_min"])]
    if sc.get("pb_max") is not None:
        df = df[(df["pb"] > 0) & (df["pb"] <= float(sc["pb_max"]))]

    prefiltered = len(df)
    df = df.sort_values("yield", ascending=False).head(int(sc.get("prefilter_limit", 150)))

    need_tech = any([sc.get("above_ma60"), sc.get("ma60_rising"),
                     sc.get("max_above_ma20_pct") is not None, sc.get("min_avg_volume_lots_20d")])
    tech_ok = True
    results = []
    hist = get_history({c: df.at[c, "market"] for c in df.index}) if need_tech and len(df) else {}
    if need_tech and len(df) and not hist:
        tech_ok = False
        WARNINGS.append("歷史股價抓不到，今天的候選名單沒有經過均線與均量篩選")

    funnel = {"checked": len(df), "history": 0, "ma60": 0, "rising": 0, "ma20": 0, "volume": 0}
    for code, r in df.iterrows():
        info = {"code": code, "name": r["name"], "close": r["close"], "pe": r["pe"],
                "yield": r["yield"], "pb": r["pb"], "held": code in held, "notes": []}
        h = hist.get(code)
        if need_tech and tech_ok:
            if h is None or len(h) < 80:
                continue
            funnel["history"] += 1
            close = h["Close"]
            ma20 = close.rolling(20).mean()
            ma60 = close.rolling(60).mean()
            last_ma20, last_ma60 = float(ma20.iloc[-1]), float(ma60.iloc[-1])
            prev_ma60 = float(ma60.iloc[-21])
            avg_vol = float(h["Volume"].tail(20).mean()) / 1000
            px = float(close.iloc[-1])          # 最新收盤（Yahoo 比證交所開放資料更新得快）
            info["close"] = px
            if sc.get("above_ma60") and px <= last_ma60:
                continue
            funnel["ma60"] += 1
            if sc.get("ma60_rising") and last_ma60 <= prev_ma60:
                continue
            funnel["rising"] += 1
            if sc.get("max_above_ma20_pct") is not None and px > last_ma20 * (1 + float(sc["max_above_ma20_pct"]) / 100):
                continue
            funnel["ma20"] += 1
            if sc.get("min_avg_volume_lots_20d") and avg_vol < float(sc["min_avg_volume_lots_20d"]):
                continue
            funnel["volume"] += 1
            info["dist_ma20"] = (px / last_ma20 - 1) * 100
            info["avg_vol"] = avg_vol
        results.append(info)

    results.sort(key=lambda x: (-(x["yield"] if not math.isnan(x["yield"]) else 0)))
    return {"results": results[: int(sc.get("top_n", 15))], "total_matched": len(results),
            "prefiltered": prefiltered, "tech_ok": tech_ok and need_tech, "funnel": funnel}


def scan_dip(cfg: dict, market: pd.DataFrame, held: set[str]) -> dict | None:
    """跌深觀察名單：估值便宜、從高點跌深、開始止穩"""
    sc = cfg.get("scan", {}) or {}
    dc = cfg.get("scan_dip", {}) or {}
    if not dc.get("enabled", False):
        return None
    df = base_universe(sc, market)
    df = df[(df["pe"] > 0) & (df["pe"] <= float(dc.get("pe_max", 12)))]
    df = df[df["yield"] >= float(dc.get("yield_min", 5))]
    df = df[(df["pb"] > 0) & (df["pb"] <= float(dc.get("pb_max", 1.5)))]
    prefiltered = len(df)
    df = df.sort_values("yield", ascending=False).head(int(sc.get("prefilter_limit", 150)))

    hist = get_history({c: df.at[c, "market"] for c in df.index}) if len(df) else {}
    if len(df) and not hist:
        WARNINGS.append("歷史股價抓不到，今天沒有跌深觀察名單")
        return {"results": [], "total_matched": 0, "prefiltered": prefiltered, "funnel": None}

    min_drop = float(dc.get("min_drop_from_high_pct", 20))
    days = int(dc.get("no_new_low_days", 5))
    min_vol = float(dc.get("min_avg_volume_lots_20d", 500))
    funnel = {"checked": len(df), "history": 0, "drop": 0, "no_low": 0, "ma5": 0, "volume": 0}
    results = []
    for code, r in df.iterrows():
        h = hist.get(code)
        if h is None or len(h) < 65:
            continue
        funnel["history"] += 1
        close = h["Close"].astype(float)
        px = float(close.iloc[-1])
        last60 = close.tail(60)
        high60 = float(last60.max())
        drop = (1 - px / high60) * 100
        if drop < min_drop:
            continue
        funnel["drop"] += 1
        low_pos = int(last60.values.argmin())          # 60 日最低點出現的位置
        if low_pos >= len(last60) - days:              # 最低點在最近幾天內 = 還在創新低
            continue
        funnel["no_low"] += 1
        ma5 = float(close.tail(5).mean())
        if px < ma5:
            continue
        funnel["ma5"] += 1
        avg_vol = float(h["Volume"].tail(20).mean()) / 1000
        if avg_vol < min_vol:
            continue
        funnel["volume"] += 1
        results.append({"code": code, "name": r["name"], "close": px, "pe": r["pe"], "yield": r["yield"],
                        "pb": r["pb"], "held": code in held, "drop": drop,
                        "off_low": (px / float(last60.min()) - 1) * 100})

    results.sort(key=lambda x: -x["yield"])
    return {"results": results[: int(dc.get("top_n", 10))], "total_matched": len(results),
            "prefiltered": prefiltered, "funnel": funnel}


# ---------------------------------------------------------------- 訊息

def build_message(trade_date: date, port: dict, watch: list[str], scan: dict | None,
                  dip: dict | None = None, stops: dict | None = None, alloc: dict | None = None,
                  disc: dict | None = None) -> str:
    out = [f"📊 盤後日報 {trade_date.isoformat()}", ""]

    out.append("【需要處理】")
    todo = port["alerts"] + (stops["alerts"] if stops else []) + (alloc["alerts"] if alloc else []) + watch \
        + (disc["alerts"] if disc else [])
    out += todo if todo else ["今天沒有觸發任何規則"]
    out.append("")

    if disc and disc["lines"]:
        out.append("【營收與財報】")
        out += disc["lines"]
        out.append("")

    out.append("【組合狀況】")
    out += port["summary"]
    out.append("")

    if port["lines"]:
        out.append("【持股】")
        out += port["lines"]
        out.append("")

    if alloc and alloc["lines"]:
        out.append("【資產配置】")
        out += alloc["lines"]
        out.append("")

    if stops and stops["lines"]:
        out.append("【停損檢查】")
        out += stops["lines"]
        out.append("")

    if scan is not None:
        out.append(f"【A 趨勢名單】符合條件 {scan['total_matched']} 檔（基本面初選 {scan['prefiltered']} 檔）")
        if not scan["results"]:
            out.append("今天沒有符合全部條件的股票")
        f = scan.get("funnel")
        if f and scan.get("tech_ok"):
            out.append(f"篩選過程：取殖利率前 {f['checked']} 檔 → 有歷史股價 {f['history']} → 站上季線 {f['ma60']} → 季線上彎 {f['rising']} → 未追高 {f['ma20']} → 均量足夠 {f['volume']}")
        for i, r in enumerate(scan["results"], 1):
            extra = f"，距月線 {pct(r['dist_ma20'])}" if "dist_ma20" in r else ""
            held = "（已持有）" if r["held"] else ""
            out.append(f"{i}. {r['code']} {r['name']}{held} 收 {num(r['close'])}｜殖利率 {num(r['yield'], 1)}%｜本益比 {num(r['pe'], 1)}｜淨值比 {num(r['pb'], 2)}{extra}")
        out.append("")

    if dip is not None:
        out.append(f"【B 跌深觀察名單】符合條件 {dip['total_matched']} 檔（便宜股初選 {dip['prefiltered']} 檔）")
        if not dip["results"]:
            out.append("今天沒有跌深且止穩的股票")
        f = dip.get("funnel")
        if f:
            out.append(f"篩選過程：取殖利率前 {f['checked']} 檔 → 有歷史股價 {f['history']} → 跌幅夠深 {f['drop']} → 未再創低 {f['no_low']} → 站上5日線 {f['ma5']} → 均量足夠 {f['volume']}")
        for i, r in enumerate(dip["results"], 1):
            held = "（已持有）" if r["held"] else ""
            out.append(f"{i}. {r['code']} {r['name']}{held} 收 {num(r['close'])}｜殖利率 {num(r['yield'], 1)}%｜本益比 {num(r['pe'], 1)}｜距高點 -{r['drop']:.0f}%｜離低點 {pct(r['off_low'])}")
        out.append("⚠️ B 名單風險較高：止穩可能失效，殖利率與本益比是過去數字，小心價值陷阱。")
        out.append("")

    if scan is not None or dip is not None:
        out.append("候選只是研究清單：依計畫書第五章寫好買進理由與出場條件後才可下單。")
        out.append("")

    if WARNINGS:
        out.append("【系統提醒】")
        out += [f"・{w}" for w in WARNINGS]

    return "\n".join(out).strip()


def send_telegram(text: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("（沒有設定 Telegram，只輸出到畫面）")
        return
    parts, buf = [], ""
    for line in text.split("\n"):
        if len(buf) + len(line) + 1 > 3500:
            parts.append(buf)
            buf = ""
        buf += line + "\n"
    if buf.strip():
        parts.append(buf)
    for p in parts:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": chat_id, "text": p, "disable_web_page_preview": True},
                          timeout=30)
        if r.status_code != 200:
            print(f"Telegram 傳送失敗：{r.status_code} {r.text}")
            sys.exit(1)


# ---------------------------------------------------------------- 主程式

def run() -> None:
    cfg = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    force = os.environ.get("FORCE_RUN", "").lower() in ("1", "true", "yes")
    global DATA_CUTOFF
    now = datetime.now(TZ)
    today = now.date()
    last_run = now.hour >= LAST_RUN_HOUR
    market_done = (now.hour, now.minute) >= MARKET_DONE
    # 收盤前執行（例如 GitHub 排程嚴重延遲到隔天上午，或白天手動執行）：
    # 不用今天的盤中價格，改做「最近一個完整交易日」的日報
    DATA_CUTOFF = None if market_done else today - timedelta(days=1)

    state = load_state()
    closed = {str(x)[:10] for x in (cfg.get("market_holidays") or [])}
    if not force and market_done and today.isoformat() in closed:
        if state.get("holiday_notice") != today.isoformat():
            nxt = today + timedelta(days=1)
            while nxt.weekday() > 4 or nxt.isoformat() in closed:
                nxt += timedelta(days=1)
            send_telegram(f"🏖️ 今天（{today.month}/{today.day}）台股休市，沒有日報。\n下一個交易日：{nxt.month}/{nxt.day}（{'一二三四五'[nxt.weekday()]}）")
            state["holiday_notice"] = today.isoformat()
            save_state(state)
        print(f"{today} 休市，不產生日報。")
        return
    if not force and market_done and state.get("last_sent") == today.isoformat():
        print(f"今天（{today}）的日報已經送過，不重複發送。")
        return

    try:
        market = load_market(bool((cfg.get("scan") or {}).get("include_otc", True)))
    except Exception as e:  # noqa: BLE001
        msg = f"⚠️ 盤後分析失敗：抓不到證交所資料，明天會再試一次。\n（{e}）"
        print(msg)
        send_telegram(msg)
        sys.exit(1)

    dates = market["date"].dropna()
    api_date = max(dates) if len(dates) else None

    # 證交所網站版當日收盤：比 OpenAPI 早更新，直接覆蓋上市股票的收盤價與成交量
    rwd_date, rwd = load_twse_today()
    if rwd_date and DATA_CUTOFF and rwd_date > DATA_CUTOFF:
        rwd_date, rwd = None, pd.DataFrame()
    if rwd_date and (api_date is None or rwd_date > api_date) and len(rwd):
        idx = market.index.intersection(rwd.index)
        idx = [c for c in idx if market.at[c, "market"] == "TW"]
        market.loc[idx, "close"] = rwd.loc[idx, "close"].values
        market.loc[idx, "volume"] = rwd.loc[idx, "volume"].values
        market.loc[idx, "date"] = rwd_date

    y_date = yahoo_trade_date()
    candidates = [d for d in (api_date, rwd_date, y_date) if d]
    trade_date = max(candidates) if candidates else today
    if not force and str(state.get("last_sent") or "") >= trade_date.isoformat():
        print(f"{trade_date} 的日報已經送過（最後送出 {state.get('last_sent')}），不重複發送。")
        return
    if market_done and trade_date != today and not force:
        msg = f"今天（{today}）還沒有新的收盤資料（最新為 {trade_date}）。"
        if last_run and state.get("no_data_notice") != today.isoformat():
            send_telegram(f"ℹ️ {msg}\n可能是休市日；若今天有開盤，代表資料來源異常，可到 GitHub Actions 手動重跑。")
            state["no_data_notice"] = today.isoformat()
            save_state(state)
        print(msg + ("已通知。" if last_run else "稍後的排程會再試一次。"))
        return

    # 持股與觀察清單的收盤價一律用 Yahoo 該交易日的日 K 確認：
    # 證交所開放資料的「日期」欄位可能比實際股價晚一天（2026-12 發現日報股價落後一天）
    codes = [str(h["code"]).strip() for h in (cfg.get("holdings") or [])
             if str(h.get("market", "")).upper() != "US"]
    codes += [str(w.get("code", "")).strip() for w in (cfg.get("watchlist") or [])]
    codes = [c for c in codes if c]
    hist = get_history({c: (market.at[c, "market"] if c in market.index else "TW") for c in codes})
    stale = []
    for c in codes:
        h = hist.get(c)
        if c not in market.index:
            continue
        if h is not None and len(h) and pd.Timestamp(h.index[-1]).date() == trade_date:
            market.at[c, "close"] = float(h["Close"].iloc[-1])
        else:
            last = pd.Timestamp(h.index[-1]).date() if h is not None and len(h) else api_date
            stale.append(f"{c}（{last}）")
    if stale:
        WARNINGS.append(f"以下持股找不到 {trade_date} 的收盤價，暫用較早的價格：" + "、".join(stale))

    port = check_portfolio(cfg, market, trade_date, state)
    try:
        weekly = weekly_check_due(cfg, state, trade_date)
        stops = check_stops(cfg, port, market, trade_date, weekly)
        if weekly:
            port["state"]["trail_checked"] = trade_date.isoformat()
        elif state.get("trail_checked"):
            port["state"]["trail_checked"] = state["trail_checked"]
    except Exception as e:  # noqa: BLE001
        WARNINGS.append(f"停損檢查失敗：{e}")
        stops = None
    try:
        alloc = check_allocation(cfg, port, trade_date)
    except Exception as e:  # noqa: BLE001
        WARNINGS.append(f"配置檢查失敗：{e}")
        alloc = None
    watch = check_watchlist(cfg, market)
    try:
        disc = check_disclosures(cfg, state, datetime.now(TZ).date())
    except Exception as e:  # noqa: BLE001
        WARNINGS.append(f"營收與財報檢查失敗：{e}")
        disc = None
    scan = scan_market(cfg, market, port["held"]) if (cfg.get("scan") or {}).get("enabled", True) else None
    dip = scan_dip(cfg, market, port["held"])

    text = build_message(trade_date, port, watch, scan, dip, stops, alloc, disc)
    print(text)

    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(text + "\n", encoding="utf-8")
    send_telegram(text)
    port["state"]["last_sent"] = trade_date.isoformat()
    port["state"]["disclosures"] = disc["seen"] if disc else (state.get("disclosures") or {})
    save_state(port["state"])


def main() -> None:
    try:
        run()
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        try:
            send_telegram(f"⚠️ 盤後分析程式出錯，今天的日報沒有產生。\n錯誤：{type(e).__name__}: {e}\n請到 GitHub Actions 看紀錄，或把這則訊息傳給 Claude。")
        finally:
            sys.exit(1)


if __name__ == "__main__":
    main()
