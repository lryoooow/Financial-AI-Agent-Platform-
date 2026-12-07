"""Market overview with explicit index identities and source-specific timestamps."""

import asyncio
import datetime as dt
from typing import Any

import pandas as pd

from ..agents._utils import _timed_call
from ..cache import quote_cache, slow_cache
from . import clean_for_json, make_provenance, now_cst
from . import market_provider as providers
from .market import _ensure_fresh, _get_spot_em_df

INDICES = (
    ("000001.SH", "上证指数"), ("399001.SZ", "深证成指"), ("399006.SZ", "创业板指"),
    ("000688.SH", "科创50"), ("000300.SH", "沪深300"),
)
_LOCK = asyncio.Lock()


def index_quote(code: str, name: str) -> dict:
    for label, provider in (("sina", providers.sina_realtime), ("tencent", providers.tencent_realtime)):
        try:
            result = provider(code, index=True)
            _ensure_fresh(result, kind="quote")
            return {**result, "name": name, "code": code, "kind": "index"}
        except Exception:
            continue
    return {
        "code": code, "name": name, "kind": "index", "price": None, "changePct": None,
        "provenance": make_provenance(source="none", endpoint="index-quote", error="指数行情暂不可用"),
    }


def _latest_pool_date() -> dt.date:
    from .context import is_trading_day

    now = now_cst()
    day = now.date()
    if now.hour < 9 or (now.hour == 9 and now.minute < 30) or not is_trading_day(now):
        day -= dt.timedelta(days=1)
        for _ in range(15):
            if is_trading_day(dt.datetime.combine(day, dt.time(15, 0))):
                break
            day -= dt.timedelta(days=1)
    return day


_TURNOVER_EM_FAIL_AT = 0.0
_TURNOVER_EM_BREAKER_S = 300.0
_LEGU_ACTIVITY_FAIL_AT = 0.0
_LEGU_ACTIVITY_BREAKER_S = 180.0
_EM_FLOW_FAIL_AT = 0.0
_EM_FLOW_BREAKER_S = 180.0


def _prev_trading_day(day: dt.date) -> dt.date:
    from .context import is_trading_day

    prev = day - dt.timedelta(days=1)
    for _ in range(15):
        if is_trading_day(dt.datetime.combine(prev, dt.time(15, 0))):
            return prev
        prev -= dt.timedelta(days=1)
    return prev


def _official_exchange_turnover(day: dt.date) -> float | None:
    """从上交所/深交所官方统计抓取指定历史交易日沪深股票成交总额（元），结果按日缓存 6 小时。"""
    import akshare as ak

    ymd = day.strftime("%Y%m%d")
    cache_key = f"official-exchange-turnover:{ymd}"
    cached = slow_cache.get(cache_key)
    if cached is not None:
        return cached
    providers.configure_market_network()
    sse_yuan = None
    szse_yuan = None
    try:
        df_sse = ak.stock_sse_deal_daily(date=ymd)
        if df_sse is not None and not df_sse.empty and "单日情况" in df_sse.columns and "股票" in df_sse.columns:
            row = df_sse[df_sse["单日情况"].astype(str).str.strip() == "成交金额"]
            if not row.empty:
                val = pd.to_numeric(row.iloc[0]["股票"], errors="coerce")
                if pd.notna(val) and float(val) > 0:
                    sse_yuan = float(val) * 1e8  # 上交所单位：亿元 → 元
    except Exception:
        sse_yuan = None
    try:
        df_szse = ak.stock_szse_summary(date=ymd)
        if df_szse is not None and not df_szse.empty and "证券类别" in df_szse.columns and "成交金额" in df_szse.columns:
            row = df_szse[df_szse["证券类别"].astype(str).str.strip() == "股票"]
            if not row.empty:
                val = pd.to_numeric(row.iloc[0]["成交金额"], errors="coerce")
                if pd.notna(val) and float(val) > 0:
                    szse_yuan = float(val)  # 深交所单位：元
    except Exception:
        szse_yuan = None
    if sse_yuan is not None and szse_yuan is not None:
        total = float(sse_yuan + szse_yuan)
        slow_cache.set(cache_key, total, ttl=21600)
        return total
    return None


def _market_totals() -> dict:
    global _LEGU_ACTIVITY_FAIL_AT
    import time
    import akshare as ak

    providers.configure_market_network()
    # 1. 优先尝试乐咕乐股（含涨跌平与涨跌停）；504/失败时熔断 180s，避免每次 5s 阻塞。
    if hasattr(ak, "stock_market_activity_legu") and (time.monotonic() - _LEGU_ACTIVITY_FAIL_AT >= _LEGU_ACTIVITY_BREAKER_S):
        try:
            df_legu = ak.stock_market_activity_legu()
            if df_legu is not None and not df_legu.empty:
                kv = {str(r.get("item") or "").strip(): r.get("value") for _, r in df_legu.iterrows()}
                up = int(float(kv.get("上涨") or 0))
                down = int(float(kv.get("下跌") or 0))
                flat = int(float(kv.get("平盘") or 0))
                limit_up = int(float(kv.get("涨停") or 0)) if kv.get("涨停") is not None else None
                limit_down = int(float(kv.get("跌停") or 0)) if kv.get("跌停") is not None else None
                total = up + down + flat
                if total > 0:
                    prov = make_provenance(source="legulegu", endpoint="stock_market_activity_legu")
                    return {
                        "up": up,
                        "down": down,
                        "flat": flat,
                        "count": total,
                        "limit_up": limit_up,
                        "limit_down": limit_down,
                        "turnover_yuan": None,
                        "previous_turnover_yuan": None,
                        "turnover_change_yuan": None,
                        "provenance": prov,
                        "limit_up_provenance": prov,
                        "limit_down_provenance": prov,
                    }
        except Exception:
            _LEGU_ACTIVITY_FAIL_AT = time.monotonic()

    # 2. 快速兜底：同花顺 90 个行业板块汇总（~0.2s，单请求覆盖全 A 股涨跌家数，避免东财 14s 超时）
    if hasattr(ak, "stock_board_industry_summary_ths"):
        try:
            df_ths = ak.stock_board_industry_summary_ths()
            if df_ths is not None and not df_ths.empty and "上涨家数" in df_ths.columns and "下跌家数" in df_ths.columns:
                up = int(pd.to_numeric(df_ths["上涨家数"], errors="coerce").fillna(0).sum())
                down = int(pd.to_numeric(df_ths["下跌家数"], errors="coerce").fillna(0).sum())
                total = up + down
                if total > 0:
                    prov = {
                        **make_provenance(source="ths", endpoint="stock_board_industry_summary_ths"),
                        "note": "同花顺行业板块涨跌家数聚合（不含平盘与涨跌停明细）",
                    }
                    return {
                        "up": up,
                        "down": down,
                        "flat": None,
                        "count": total,
                        "limit_up": None,
                        "limit_down": None,
                        "turnover_yuan": None,
                        "previous_turnover_yuan": None,
                        "turnover_change_yuan": None,
                        "provenance": prov,
                    }
        except Exception:
            pass

    frame = _get_spot_em_df()
    if frame is None or frame.empty:
        raise ValueError("全市场行情未返回数据")
    change = pd.to_numeric(frame["涨跌幅"], errors="coerce").dropna()
    days = _latest_pool_date()
    payload = {
        "up": int((change > 0).sum()), "down": int((change < 0).sum()), "flat": int((change == 0).sum()),
        "count": int(change.size), "limit_up": None, "limit_down": None,
        "turnover_yuan": None, "previous_turnover_yuan": None, "turnover_change_yuan": None,
        "provenance": make_provenance(source="eastmoney", endpoint="stock_zh_a_spot_em"),
    }
    for key, endpoint in (("limit_up", ak.stock_zt_pool_em), ("limit_down", ak.stock_zt_pool_dtgc_em)):
        try:
            pool = endpoint(date=days.strftime("%Y%m%d"))
            if pool is not None:
                payload[key] = len(pool)
                payload[f"{key}_provenance"] = make_provenance(
                    source="eastmoney", endpoint=endpoint.__name__, raw_value=days.isoformat(),
                )
        except Exception:
            continue
    return payload


def _exchange_turnover() -> dict:
    import time
    import akshare as ak

    from .context import is_trading_day

    global _TURNOVER_EM_FAIL_AT
    if getattr(ak, "__file__", None) and (time.time() - _TURNOVER_EM_FAIL_AT < _TURNOVER_EM_BREAKER_S):
        return {}

    now = now_cst()
    start = (now - dt.timedelta(days=25)).strftime("%Y%m%d")
    end = now.strftime("%Y%m%d")
    try:
        first = ak.stock_zh_index_daily_em(symbol="sh000001", start_date=start, end_date=end)
        second = ak.stock_zh_index_daily_em(symbol="sz399106", start_date=start, end_date=end)
    except Exception:
        _TURNOVER_EM_FAIL_AT = time.time()
        return {}
    if first.empty or second.empty:
        return {}
    common = first[["date", "amount"]].merge(second[["date", "amount"]], on="date").sort_values("date")
    common = common.dropna().drop_duplicates("date", keep="last")
    if common.empty:
        return {}
    current = common.iloc[-1]
    day = dt.date.fromisoformat(str(current["date"])[:10])
    partial = day == now.date() and now.hour < 15
    current_total = float(current["amount_x"] + current["amount_y"])
    previous_day = day - dt.timedelta(days=1)
    while not is_trading_day(dt.datetime.combine(previous_day, dt.time())):
        previous_day -= dt.timedelta(days=1)
    historical = common[common["date"].astype(str).str[:10] == previous_day.isoformat()]
    previous = historical.iloc[-1] if not historical.empty else None
    previous_total = float(previous["amount_x"] + previous["amount_y"]) if previous is not None else None
    return {
        "trading_date": day.isoformat(), "comparison_date": previous_day.isoformat() if previous_total is not None else None,
        "turnover_yuan": current_total, "previous_turnover_yuan": previous_total,
        "turnover_change_yuan": current_total - previous_total if previous_total is not None and not partial else None,
        "turnover_partial": partial,
        "turnover_provenance": {
            **make_provenance(source="eastmoney", endpoint="stock_zh_index_daily_em", raw_value=["sh000001", "sz399106"]),
            "note": "上证综指与深证综指对应市场成交额",
        },
    }


def _fetch_sector_fund_flows() -> tuple[dict[str, float], str, dict]:
    """拉取行业资金流：优先东财行业资金流（与申万一级同名映射），断连时自动切同花顺行业资金流。

    返回 (name_to_net_flow_yuan, source_key, fund_flows_summary)。
    """
    import time
    import akshare as ak

    global _EM_FLOW_FAIL_AT
    providers.configure_market_network()
    flows: dict[str, float] = {}
    records: list[dict] = []

    if time.monotonic() - _EM_FLOW_FAIL_AT >= _EM_FLOW_BREAKER_S or _EM_FLOW_FAIL_AT == 0.0:
        try:
            reference = ak.stock_sector_fund_flow_rank(indicator="今日", sector_type="行业资金流")
            for row in reference.to_dict(orient="records"):
                name = str(row.get("名称") or "").strip()
                value = pd.to_numeric(row.get("今日主力净流入-净额"), errors="coerce")
                chg = pd.to_numeric(row.get("今日涨跌幅"), errors="coerce")
                if name and pd.notna(value):
                    fv = float(value)
                    flows[name] = fv
                    records.append({
                        "name": name,
                        "changePct": round(float(chg), 2) if pd.notna(chg) else None,
                        "net_flow_yuan": fv,
                        "leader": str(row.get("今日主力净流入最大股") or "").strip() or None,
                    })
            if records:
                by_flow = sorted(records, key=lambda r: r["net_flow_yuan"], reverse=True)
                summary = {
                    "source": "东方财富行业资金流",
                    "source_key": "eastmoney",
                    "inflows": [r for r in by_flow if r["net_flow_yuan"] > 0][:6],
                    "outflows": [r for r in reversed(by_flow) if r["net_flow_yuan"] < 0][:6],
                }
                return flows, "eastmoney", summary
        except Exception:
            _EM_FLOW_FAIL_AT = time.monotonic()

    # 备源：同花顺即时行业资金流（~0.3s，90 个细分行业，含净额/涨跌幅/领涨股）
    if hasattr(ak, "stock_fund_flow_industry"):
        try:
            df_ths = ak.stock_fund_flow_industry(symbol="即时")
            if df_ths is not None and not df_ths.empty and "行业" in df_ths.columns and "净额" in df_ths.columns:
                for row in df_ths.to_dict(orient="records"):
                    name = str(row.get("行业") or "").strip()
                    net_yi = pd.to_numeric(row.get("净额"), errors="coerce")
                    chg = pd.to_numeric(row.get("行业-涨跌幅"), errors="coerce")
                    if name and pd.notna(net_yi):
                        fv = float(net_yi) * 1e8  # 同花顺单位：亿元 → 元
                        flows[name] = fv
                        records.append({
                            "name": name,
                            "changePct": round(float(chg), 2) if pd.notna(chg) else None,
                            "net_flow_yuan": fv,
                            "leader": str(row.get("领涨股") or "").strip() or None,
                        })
                if records:
                    by_flow = sorted(records, key=lambda r: r["net_flow_yuan"], reverse=True)
                    summary = {
                        "source": "同花顺行业资金流",
                        "source_key": "ths",
                        "inflows": [r for r in by_flow if r["net_flow_yuan"] > 0][:6],
                        "outflows": [r for r in reversed(by_flow) if r["net_flow_yuan"] < 0][:6],
                    }
                    return flows, "ths", summary
        except Exception:
            pass

    return {}, "", {"source": "", "source_key": "", "inflows": [], "outflows": []}


def _industry_heat_with_flows() -> tuple[list[dict], dict]:
    import akshare as ak

    frame = ak.index_realtime_sw(symbol="一级行业")
    flows, flow_src, flow_summary = _fetch_sector_fund_flows()
    flow_ep = "stock_sector_fund_flow_rank" if flow_src == "eastmoney" else "stock_fund_flow_industry"
    result = []
    for row in frame.to_dict(orient="records"):
        prev, price = pd.to_numeric(row.get("昨收盘"), errors="coerce"), pd.to_numeric(row.get("最新价"), errors="coerce")
        if pd.isna(prev) or pd.isna(price) or prev <= 0 or price <= 0:
            continue
        name = str(row.get("指数名称") or "")
        result.append({
            "code": f"{row['指数代码']}.SI", "name": name, "changePct": round((price / prev - 1) * 100, 2),
            "net_flow_yuan": flows.get(name),
            "provenance": make_provenance(source="shenwan", endpoint="index_realtime_sw"),
            "flow_provenance": make_provenance(source=flow_src, endpoint=flow_ep) if (flow_src and name in flows) else None,
        })
    return sorted(result, key=lambda row: row["changePct"], reverse=True), flow_summary


def _industry_heat() -> list[dict]:
    items, _ = _industry_heat_with_flows()
    return items


async def market_overview(refresh: bool = False) -> dict:
    async with _LOCK:
        if not refresh and (cached := quote_cache.get("market-overview")) is not None:
            return cached
        jobs = [*(_timed_call(index_quote, code, name, timeout=7) for code, name in INDICES)]
        jobs.extend((_timed_call(_market_totals, timeout=14), _timed_call(_industry_heat_with_flows, timeout=14),
                     _timed_call(_exchange_turnover, timeout=8)))
        results = await asyncio.gather(*jobs)
        indices = [
            result or {
                "code": code, "name": name, "price": None, "changePct": None,
                "provenance": make_provenance(source="none", endpoint="index-quote", error=err),
            }
            for (code, name), (result, _, err) in zip(INDICES, results[:5])
        ]
        breadth, _, breadth_error = results[5]
        ind_bundle, _, industry_error = results[6]
        industries, fund_flows = ind_bundle if isinstance(ind_bundle, tuple) else (ind_bundle or [], {"source": "", "source_key": "", "inflows": [], "outflows": []})
        turnover, _, _ = results[7]
        turnover = dict(turnover or {})
        now = now_cst()
        if not turnover.get("turnover_yuan"):
            sh_idx = next((it for it in indices if it.get("code") == "000001.SH"), {})
            sz_idx = next((it for it in indices if it.get("code") == "399001.SZ"), {})
            sh_amt, sz_amt = sh_idx.get("amount"), sz_idx.get("amount")
            if isinstance(sh_amt, (int, float)) and isinstance(sz_amt, (int, float)) and (sh_amt + sz_amt) > 0:
                t_day = str(sh_idx.get("trading_date") or sz_idx.get("trading_date") or "")[:10]
                is_partial = bool(t_day == now.date().isoformat() and now.hour < 15)
                turnover = {
                    "trading_date": t_day or None,
                    "comparison_date": None,
                    "turnover_yuan": float(sh_amt + sz_amt),
                    "previous_turnover_yuan": None,
                    "turnover_change_yuan": None,
                    "turnover_partial": is_partial,
                    "turnover_provenance": {
                        **make_provenance(source=str((sh_idx.get("provenance") or {}).get("source") or "direct"), endpoint="index-quote-amount"),
                        "note": "沪深指数快照成交额合计",
                    },
                }
        # 若东财历史成交接口不可用导致缺上一交易日对比，自动从上交所/深交所官方日成交统计补齐
        if (
            turnover.get("turnover_yuan")
            and turnover.get("previous_turnover_yuan") is None
            and not turnover.get("turnover_partial")
            and turnover.get("trading_date")
        ):
            try:
                cur_day = dt.date.fromisoformat(str(turnover["trading_date"])[:10])
                prev_day = _prev_trading_day(cur_day)
                prev_total, _, _ = await _timed_call(_official_exchange_turnover, prev_day, timeout=7)
                if isinstance(prev_total, (int, float)) and prev_total > 0:
                    turnover["previous_turnover_yuan"] = float(prev_total)
                    turnover["comparison_date"] = prev_day.isoformat()
                    turnover["turnover_change_yuan"] = float(turnover["turnover_yuan"]) - float(prev_total)
                    prov = dict(turnover.get("turnover_provenance") or {})
                    prov["note"] = "当日取自沪深指数快照成交额合计；上一交易日取自上交所/深交所官方统计"
                    turnover["turnover_provenance"] = prov
            except Exception:
                pass
        result = clean_for_json({
            "indices": indices, "breadth": {**(breadth or {"provenance": make_provenance(
                source="none", endpoint="market-breadth", error=breadth_error or "全市场数据不可用",
            )}), **turnover},
            "turnover_dates": {key: turnover.get(key) for key in ("trading_date", "comparison_date")},
            "industries": industries or [], "industry_error": industry_error,
            "fund_flows": fund_flows,
            "leaders": (industries or [])[:6], "laggards": list(reversed((industries or [])[-6:])),
        })
        quote_cache.set("market-overview", result, ttl=30)
        return result
