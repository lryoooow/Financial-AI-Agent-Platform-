"""行情数据：国内直连优先（Sina/Tencent/Eastmoney-direct），AkShare 最后兜底。

根因修复：之前 AkShare（东方财富，慢且常 RemoteDisconnected）被放在第一位，
单个请求能挂死事件循环；且每个 async 路由直接同步调用它 → 阻塞整个 asyncio loop → 全界面卡死。
现在直连免费源优先（秒级），AkShare 仅在直连全失败时兜底；耗时短的接口不会拖垮页面。

失败链路仍逐源记录 attempts（前端可显示"腾讯源成功 / AkShare 失败但已切换"），绝不伪造数据。
所有 provenance 携带 source / trading_date / attempts / elapsed_ms。

前端契约（A 股红涨绿跌）：
- quote：Stock 快照
- intraday：[{time, price, avg, volume}]（5 分钟一点）
- kline：[{date:YYYY-MM-DD, open, close, high, low, volume, ma5, ma10, ma20}]
- book：{asks:[{label, price, vol}], bids:[...]}
- indicators：[{name, value(str), signal}]
"""

from __future__ import annotations

import datetime as dt
import logging
import math
import time
from typing import List, Optional

import pandas as pd

from ..cache import quote_cache
from . import clean_for_json, make_provenance, now_iso
from . import market_provider
from .entity import BJ_PREFIXES, SH_PREFIXES, normalize_ticker, stock_ticker, to_market_ticker
from .market_provider import _fmt_amount, _fmt_volume, _opt_n

logger = logging.getLogger(__name__)

# 诊断记录便捷别名（最近 N 次行情尝试，供 /api/market/diagnostics 与 /api/evidence/status 暴露）
_record = market_provider.record


def _today() -> str:
    # 交易日以北京时间为准（与 _requires_today_* 同口径；非东八区机器上本地日期会错一天）
    return _now_cst().date().isoformat()


def _parse_date(value: str) -> Optional[dt.date]:
    if not value:
        return None
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except Exception:  # noqa: BLE001
        return None


def _now_cst() -> dt.datetime:
    """当前北京时刻（v1.6.3 E：盘前/盘后与交易日判断此前用本地时区，非东八区机器
    系统性误判——海外部署/旅行场景下，A股交易时段被当成盘前，旧快照被盖今日戳）。"""
    from zoneinfo import ZoneInfo
    return dt.datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)


def _requires_today_intraday(now: Optional[dt.datetime] = None) -> bool:
    """交易日上午开盘后，分时不能继续展示上一交易日。"""
    from .context import calendar_is_authoritative, is_trading_day
    n = now or _now_cst()
    if not calendar_is_authoritative(n):
        return False
    return is_trading_day(n) and n.time() >= dt.time(9, 35)


def _requires_today_kline(now: Optional[dt.datetime] = None) -> bool:
    """收盘后一段时间，日 K 不能继续停留在上一交易日（同样排除节假日）。"""
    from .context import calendar_is_authoritative, is_trading_day
    n = now or _now_cst()
    if not calendar_is_authoritative(n):
        return False
    return is_trading_day(n) and n.time() >= dt.time(15, 10)


def _ensure_fresh(result: dict, *, kind: str) -> None:
    """拒绝明显陈旧的行情数据，避免明日仍画前一日线。"""
    trading_date = (
        result.get("trading_date")
        or (result.get("provenance") or {}).get("trading_date")
        or ""
    )
    got = _parse_date(trading_date)
    if not got:
        return
    now = _now_cst()
    today = now.date()
    if kind == "intraday" and _requires_today_intraday(now) and got < today:
        raise ValueError(f"分时数据仍停留在上一交易日 {got.isoformat()}，当前交易日 {today.isoformat()} 尚未更新")
    if kind == "kline" and _requires_today_kline(now) and got < today:
        raise ValueError(f"日K数据仍停留在上一交易日 {got.isoformat()}，当前交易日 {today.isoformat()} 尚未更新")
    if kind == "quote" and _requires_today_intraday(now) and got < today:
        raise ValueError(f"报价数据仍停留在上一交易日 {got.isoformat()}，当前交易日 {today.isoformat()} 尚未更新")


def _is_bj(raw: str) -> bool:
    """北交所代码（东方财富直连 secid 对 BJ 不可靠，需跳过 eastmoney-direct）。"""
    return raw.startswith(BJ_PREFIXES)


def _enrich(prov: dict, *, trading_date: str = "", attempts: Optional[list] = None) -> dict:
    """给 provenance 补 trading_date / attempts（不改 make_provenance 公共签名）。"""
    prov["trading_date"] = trading_date or ""
    if attempts is not None:
        prov["attempts"] = attempts
    return prov


# ────────────────────────────────────────────────────────────
# 数值/字符串格式化
# ────────────────────────────────────────────────────────────
def _f(v, default=0.0) -> float:
    """安全转 float。None/NaN/'-' → default。"""
    try:
        if v is None:
            return default
        f = float(v)
        if math.isnan(f) or math.isinf(f):
            return default
        return f
    except Exception:  # noqa: BLE001
        return default


def _clean_str(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and not math.isfinite(v):
        return ""
    s = str(v).strip()
    return "" if s.lower() in ("nan", "none", "<na>") else s


def _fmt_market_cap(yuan: float) -> str:
    v = _f(yuan)
    if v <= 0:
        return "—"
    if v >= 1e8:
        return f"{v/1e8:.2f}亿"
    return f"{v:.0f}"


# ────────────────────────────────────────────────────────────
# 实时快照（直连优先：Sina → Tencent → AkShare 兜底）
# ────────────────────────────────────────────────────────────
def _get_spot_em_df():
    """拉全市场快照 DataFrame（带 3s 缓存）。多个 code 共享同一次全市场拉取。

    旧实现按 spot_em:{code} 缓存单行，导致不同 code 各自触发一次全市场 3MB 拉取，
    缓存形同虚设。此处缓存整个 DataFrame，行查找复用同一份。
    """
    cached = quote_cache.get("spot_em_full")
    if cached is not None:
        return cached
    import akshare as ak

    df = ak.stock_zh_a_spot_em()
    quote_cache.set("spot_em_full", df, ttl=3)
    return df


def _get_spot_row(code: str) -> Optional[dict]:
    """从全市场快照中取单股行（带单行级缓存）。

    全市场 DataFrame 由 _get_spot_em_df 提供（多 code 共享一次拉取）；
    单行结果再按 spot_em:{code} 缓存 3s，避免重复 dict 转换。
    """
    raw = normalize_ticker(code)
    cache_key = f"spot_em:{raw}"
    cached = quote_cache.get(cache_key)
    if cached is not None:
        return cached
    df = _get_spot_em_df()
    row_df = df[df["代码"].astype(str) == raw]
    if row_df.empty:
        return None
    row = row_df.iloc[0].to_dict()
    quote_cache.set(cache_key, row, ttl=3)
    return row


def get_realtime_quote(code: str) -> dict:
    """实时快照（前端 Stock 形状）。Sina 直连 → Tencent 直连 → AkShare 兜底。"""
    try:
        raw = normalize_ticker(stock_ticker(code))
    except ValueError as exc:
        return _empty_stock("", code, str(exc))
    attempts: list[dict] = []
    t0 = time.perf_counter()

    def finish(result: dict, source: str) -> dict:
        _ensure_fresh(result, kind="quote")
        attempts.append({"source": source, "ok": True})
        _record("quote", source, True)
        result["provenance"] = _enrich(
            result.get("provenance", {}),
            trading_date=result.get("trading_date") or "",
            attempts=list(attempts),
        )
        result["elapsed_ms"] = int((time.perf_counter() - t0) * 1000)
        return result

    # 1) Sina 直连（最快；但 hq 接口无 PE/PB/总市值/行业）
    # v1.7.1（审计 A03）：取数、补数与新鲜度校验（finish 内 _ensure_fresh）放进同一个
    # try —— 旧实现在 try/else 的 else 里调 finish，过期校验抛出的异常没人接，
    # 新浪返回上一交易日报价时整个 /api/quote 直接 500，腾讯备用源一次都不会被尝试。
    try:
        result = market_provider.sina_realtime(raw)
        # v1.6.3（B1）：字段补全 —— sina 成功但缺估值字段时向 Tencent 借，
        # 不整源降级（旧实现 sina 必胜 → PE/PB/总市值/行业在行情事实块系统性缺失，
        # 报告估值段恒「未获取」，而 Tencent 同刻有全量数据）。
        missing = [f for f in ("pe", "pb", "marketCap", "industry") if not result.get(f) or result.get(f) in (0.0, "—")]
        if missing:
            try:
                tx = market_provider.tencent_realtime(raw)
                day = result.get("trading_date")
                merged = [
                    f for f in missing
                    if day and tx.get("trading_date") == day and tx.get(f) not in (None, 0.0, "", "—")
                ]
                for f in merged:
                    result[f] = tx[f]
                if merged:
                    prov = result.get("provenance") or {}
                    note = prov.get("note") or ""
                    prov["note"] = (note + f"；{','.join(merged)} 由腾讯源补全").lstrip("；")
                    prov["field_sources"] = {
                        field: {"source": "tencent", "as_of": tx.get("as_of"), "trading_date": day}
                        for field in merged
                    }
                    result["provenance"] = prov
                    _record("quote", "tencent-merge", True)
            except Exception as e:  # noqa: BLE001
                _record("quote", "tencent-merge", False, str(e))
        return finish(result, "sina")
    except Exception as e:  # noqa: BLE001
        attempts.append({"source": "sina", "ok": False, "error": str(e)})
        _record("quote", "sina", False, str(e))
        logger.debug("sina 实时失败或数据过期，尝试 Tencent：%s", e)

    # 2) Tencent 直连
    try:
        return finish(market_provider.tencent_realtime(raw), "tencent")
    except Exception as e:  # noqa: BLE001
        attempts.append({"source": "tencent", "ok": False, "error": str(e)})
        _record("quote", "tencent", False, str(e))
        logger.debug("tencent 实时失败，尝试 AkShare：%s", e)

    # 3) AkShare 兜底（最慢，字段最全：市值/行业）
    try:
        row = _get_spot_row(raw)
        if not row:
            raise ValueError(f"akshare 未找到 {raw}")
        price = _f(row.get("最新价"))
        if price <= 0:
            # v1.6.3（B4）：全市场快照对停牌股「最新价」为 0/空 —— 直接判废走
            # 结构化失败（旧实现会渲染 0.00 元的假价格，违背零幻觉）
            raise ValueError(f"akshare 快照价格无效（{raw}，最新价={row.get('最新价')}，可能停牌）")
        prev_close = _f(row.get("昨收", price))
        result = {
            "code": to_market_ticker(raw),
            "name": _clean_str(row.get("名称")),
            "exchange": _classify(raw),
            "price": price,
            "change": round(_f(row.get("涨跌额", price - prev_close)), 3),
            "changePct": round(_f(row.get("涨跌幅")), 2),
            "open": _f(row.get("今开")),
            "high": _f(row.get("最高")),
            "low": _f(row.get("最低")),
            "prevClose": prev_close,
            "volume": _fmt_volume(_f(row.get("成交量"))),  # akshare 返回手
            "turnover": _fmt_amount(_f(row.get("成交额"))),
            "marketCap": _fmt_market_cap(_f(row.get("总市值"))),
            "pe": _f(row.get("市盈率-动态")),
            "pb": _f(row.get("市净率")),
            "roe": 0.0,  # 快照无 ROE，由基本面接口补
            "industry": _clean_str(row.get("行业")),
            "as_of": "",
            "trading_date": "",
            "provenance": make_provenance(source="akshare", endpoint="stock_zh_a_spot_em", raw_value=raw),
        }
        # v1.6.0（审计 E2）：akshare 全市场快照无逐行数据时点，盘前/盘后取到的是上一交易
        # 日的旧快照却被盖上今日戳（_ensure_fresh 因此失去判旧能力）。如实标注，不伪造时点。
        result["provenance"]["note"] = "全市场快照未提供该标的数据时点。"
        return finish(result, "akshare")
    except Exception as e:  # noqa: BLE001
        attempts.append({"source": "akshare", "ok": False, "error": str(e)})
        _record("quote", "akshare", False, str(e))
        logger.debug("akshare 实时兜底也失败：%s", e)

    # 全部失败：明确标注，绝不返回假价格
    chain = " | ".join(a.get("error", "")[:80] for a in attempts if a.get("error"))
    empty = _empty_stock(
        raw, code,
        f"真实行情暂不可用（Sina/Tencent/AkShare 均失败）：{chain}",
        source="none", attempts=list(attempts),
    )
    empty["elapsed_ms"] = int((time.perf_counter() - t0) * 1000)
    return empty


def _empty_stock(
    raw: str, code: str, err: str, *,
    source: str = "akshare", endpoint: str = "stock_zh_a_spot_em",
    attempts: Optional[list] = None,
) -> dict:
    prov = make_provenance(source=source, endpoint=endpoint, error=err)
    _enrich(prov, trading_date="", attempts=attempts)
    return {
        "code": to_market_ticker(raw) or code,
        "name": "",
        "exchange": "A股",
        "price": 0.0,
        "change": 0.0,
        "changePct": 0.0,
        "open": 0.0,
        "high": 0.0,
        "low": 0.0,
        "prevClose": 0.0,
        "volume": "—",
        "turnover": "—",
        "marketCap": "—",
        "pe": 0.0,
        "pb": 0.0,
        "roe": 0.0,
        "industry": "",
        "as_of": now_iso(),
        "trading_date": "",
        "provenance": prov,
    }


def _classify(code: str) -> str:
    from .entity import _classify_exchange
    return _classify_exchange(normalize_ticker(code))


# ────────────────────────────────────────────────────────────
# 分时（直连优先：Sina(5min) → Eastmoney(重采样5min) → AkShare 兜底）
# ────────────────────────────────────────────────────────────
def get_intraday(code: str, days: int = 1) -> dict:
    """分时（09:30–15:00，5 分钟一点聚合，带均价线）。

    直连优先：Sina(scale=5) → Eastmoney(1min 重采样 5min，BJ 跳过) → AkShare 兜底。
    """
    try:
        stock_ticker(code)
    except ValueError as exc:
        return {"data": [], "trading_date": "", "provenance": make_provenance(source="local", endpoint="intraday", error=str(exc))}
    raw = normalize_ticker(code)
    if days == 5:
        try:
            return market_provider.eastmoney_intraday(raw, days=5)
        except Exception:
            return {"data": [], "trading_date": "", "provenance": make_provenance(
                source="eastmoney-direct", endpoint="trends2", error="五日分时暂不可用",
            )}
    attempts: list[dict] = []
    t0 = time.perf_counter()

    def finish(result: dict, source: str, trading_date: str = "") -> dict:
        _ensure_fresh(result, kind="intraday")
        attempts.append({"source": source, "ok": True})
        _record("intraday", source, True)
        result["provenance"] = _enrich(
            result.get("provenance", {}),
            trading_date=trading_date or result.get("trading_date", ""),
            attempts=list(attempts),
        )
        result["elapsed_ms"] = int((time.perf_counter() - t0) * 1000)
        return result

    # 1) Sina 直连（5 分钟）
    try:
        r = market_provider.sina_intraday(raw)
        return finish(r, "sina", r.get("trading_date", ""))
    except Exception as e:  # noqa: BLE001
        attempts.append({"source": "sina", "ok": False, "error": str(e)})
        _record("intraday", "sina", False, str(e))
        logger.debug("sina 分时失败，尝试东方财富直连：%s", e)

    # 2) 东方财富直连（1min 重采样 5min；BJ 跳过：secid 不可靠）
    if not _is_bj(raw):
        try:
            r = market_provider.eastmoney_intraday(raw)
            return finish(r, "eastmoney-direct", r.get("trading_date", ""))
        except Exception as e:  # noqa: BLE001
            attempts.append({"source": "eastmoney-direct", "ok": False, "error": str(e)})
            _record("intraday", "eastmoney-direct", False, str(e))
            logger.debug("东方财富直连分时失败，尝试 AkShare：%s", e)

    # 3) AkShare 兜底（1min → 5min 桶）
    try:
        import akshare as ak
        mkt = "sh" if raw.startswith(SH_PREFIXES) else (
            "bj" if _is_bj(raw) else "sz"
        )
        df = ak.stock_zh_a_minute(symbol=f"{mkt}{raw}", period="1", adjust="")
        if df is None or df.empty:
            raise ValueError("stock_zh_a_minute 空数据")
        df = df.copy()
        df["dt"] = pd.to_datetime(df["day"] if "day" in df else df.iloc[:, 0])
        for col in ("open", "high", "low", "close", "volume"):
            if col in df:
                df[col] = pd.to_numeric(df[col], errors="coerce")
        df = df.set_index("dt")
        hhmm = df.index.strftime("%H:%M")
        df = df[(hhmm >= "09:30") & (hhmm <= "15:00")]
        trading_date = ""
        if not df.empty:
            latest_trade_date = df.index.max().date()
            df = df[df.index.date == latest_trade_date]
            trading_date = str(latest_trade_date)
            today = _now_cst().date()
            if latest_trade_date == today:
                now = _now_cst()
                df = df[df.index <= now]
        bucket = df.resample("5min", label="left", closed="left")
        agg = bucket.agg(close=("close", "last"), volume=("volume", "sum")).dropna()
        agg["volume"] = agg["volume"] / 100.0  # stock_zh_a_minute 返回股，统一折算为手
        agg["price"] = agg["close"]
        agg["time"] = agg.index.strftime("%H:%M")
        cum_p = (agg["price"] * agg["volume"]).cumsum()
        cum_v = agg["volume"].cumsum()
        agg["avg"] = [
            round(float(cp / cv), 2) if cv > 0 else round(float(pr), 2)
            for cp, cv, pr in zip(cum_p, cum_v, agg["price"])
        ]
        out = [
            {"time": str(r["time"]), "price": _f(r["price"]), "avg": _f(r["avg"]), "volume": int(_f(r["volume"]))}
            for _, r in agg.iterrows()
        ]
        prov = make_provenance(source="akshare", endpoint="stock_zh_a_minute", raw_value=raw)
        return finish({"data": out, "trading_date": trading_date, "provenance": prov}, "akshare", trading_date)
    except Exception as e:  # noqa: BLE001
        attempts.append({"source": "akshare", "ok": False, "error": str(e)})
        _record("intraday", "akshare", False, str(e))
        logger.debug("akshare 分时兜底也失败：%s", e)

    chain = " | ".join(a.get("error", "")[:80] for a in attempts if a.get("error"))
    return {
        "data": [],
        "trading_date": "",
        "elapsed_ms": int((time.perf_counter() - t0) * 1000),
        "provenance": _enrich(
            make_provenance(source="none", endpoint="intraday", error=f"分时数据暂不可用：{chain}"),
            attempts=list(attempts),
        ),
    }


# ────────────────────────────────────────────────────────────
# 日 K 线（直连优先：Tencent(qfq) → Eastmoney(qfq,BJ跳过) → Sina(不复权) → AkShare 兜底）
# ────────────────────────────────────────────────────────────
def _aggregate_kline(daily: dict, period: str, n: int) -> dict:
    data = daily.get("data") or []
    if not data:
        return {**daily, "period": period}
    frame = pd.DataFrame(data)
    frame["date"] = pd.to_datetime(frame["date"])
    frame = frame.sort_values("date").set_index("date")
    groups = frame.groupby(frame.index.to_period("W-FRI" if period == "weekly" else "M"))
    bars = groups.agg(
        open=("open", "first"), close=("close", "last"), high=("high", "max"),
        low=("low", "min"), volume=("volume", "sum"),
    )
    bars["date"] = groups.apply(lambda group: group.index[-1]).astype(str)
    for window in (5, 10, 20, 60):
        bars[f"ma{window}"] = bars["close"].rolling(window).mean()
    rows = clean_for_json(bars.tail(n).to_dict(orient="records"))
    return {**daily, "data": rows, "period": period}


def get_kline(code: str, n: int = 60, adjust: str = "qfq", *, period: str = "daily") -> dict:
    """日 K 线（带 ma5/ma10/ma20）。直连优先，AkShare 兜底。"""
    try:
        stock_ticker(code)
    except ValueError as exc:
        return {"data": [], "trading_date": "", "provenance": make_provenance(source="local", endpoint="kline", error=str(exc))}
    raw = normalize_ticker(code)
    if period in ("weekly", "monthly"):
        if not _is_bj(raw):
            try:
                result = market_provider.eastmoney_kline(raw, n=n, adjust=adjust, period=period)
                _ensure_fresh(result, kind="kline")
                return {**result, "period": period, "adjust": adjust}
            except Exception:
                logger.debug("东财 %s K线不可用，尝试从日线聚合", period)
        daily = get_kline(code, min(3600, (n + 60) * (5 if period == "weekly" else 23)), adjust)
        return _aggregate_kline(daily, period, n)
    adjust_map = {"qfq": "前复权", "hfq": "后复权", "": ""}
    attempts: list[dict] = []
    t0 = time.perf_counter()

    def finish(result: dict, source: str) -> dict:
        _ensure_fresh(result, kind="kline")
        attempts.append({"source": source, "ok": True})
        _record("kline", source, True)
        result["provenance"] = _enrich(
            result.get("provenance", {}),
            trading_date=result.get("trading_date", ""),
            attempts=list(attempts),
        )
        result["elapsed_ms"] = int((time.perf_counter() - t0) * 1000)
        raw_provenance = result["provenance"].get("raw_value")
        result["adjust"] = "" if source == "sina" else adjust
        if isinstance(raw_provenance, dict) and raw_provenance.get("adjust") in ("", "qfq", "hfq"):
            result["adjust"] = raw_provenance["adjust"]
        if isinstance(raw_provenance, dict) and raw_provenance.get("adjust") == "none":
            result["adjust"] = ""
        return result

    # 1) Tencent 直连（前复权，BJ 正确）
    try:
        return finish(market_provider.tencent_kline(raw, n=n, adjust=adjust), "tencent")
    except Exception as e:  # noqa: BLE001
        attempts.append({"source": "tencent", "ok": False, "error": str(e)})
        _record("kline", "tencent", False, str(e))
        logger.debug("tencent 日K 失败，尝试东方财富直连：%s", e)

    # 2) 东方财富直连（前复权；BJ 跳过）
    if not _is_bj(raw):
        try:
            return finish(market_provider.eastmoney_kline(raw, n=n, adjust=adjust), "eastmoney-direct")
        except Exception as e:  # noqa: BLE001
            attempts.append({"source": "eastmoney-direct", "ok": False, "error": str(e)})
            _record("kline", "eastmoney-direct", False, str(e))
            logger.debug("东方财富直连日K 失败，尝试 Sina：%s", e)

    # 3) Sina 直连（不复权，明确标注）
    try:
        r = market_provider.sina_kline(raw, n=n)
        r["provenance"] = r.get("provenance", {})
        r["provenance"]["note"] = "备用源 Sina 为不复权数据，技术信号仅供参考"
        return finish(r, "sina")
    except Exception as e:  # noqa: BLE001
        attempts.append({"source": "sina", "ok": False, "error": str(e)})
        _record("kline", "sina", False, str(e))
        logger.debug("sina 日K 失败，尝试 AkShare：%s", e)

    # 4) AkShare 兜底（前复权）
    try:
        import akshare as ak
        now = _now_cst()
        end = now.strftime("%Y%m%d")
        start = (now - dt.timedelta(days=(int(n) + 25) * 3 + 90)).strftime("%Y%m%d")
        df = ak.stock_zh_a_hist(symbol=raw, period="daily", start_date=start, end_date=end, adjust=adjust)
        if df is None or df.empty:
            raise ValueError("stock_zh_a_hist 空数据")
        df = df.copy()
        df["收盘"] = pd.to_numeric(df["收盘"], errors="coerce")
        df["ma5"] = df["收盘"].rolling(5).mean()
        df["ma10"] = df["收盘"].rolling(10).mean()
        df["ma20"] = df["收盘"].rolling(20).mean()
        df["ma60"] = df["收盘"].rolling(60).mean()
        df = df.tail(int(n)).reset_index(drop=True)
        dts = pd.to_datetime(df["日期"])
        out = []
        for i, row in df.iterrows():
            d = dts.iloc[i]
            out.append({
                "date": d.strftime("%Y-%m-%d"),
                "open": _f(row["开盘"]), "close": _f(row["收盘"]),
                "high": _f(row["最高"]), "low": _f(row["最低"]),
                "volume": int(_f(row["成交量"])),
                "ma5": _opt_n(row["ma5"]), "ma10": _opt_n(row["ma10"]), "ma20": _opt_n(row["ma20"]), "ma60": _opt_n(row["ma60"]),
            })
        prov = make_provenance(
            source="akshare", endpoint="stock_zh_a_hist",
            raw_value={"code": raw, "n": n, "adjust": adjust_map.get(adjust, adjust)},
        )
        return finish({"data": out, "trading_date": out[-1]["date"] if out else "", "provenance": prov}, "akshare")
    except Exception as e:  # noqa: BLE001
        attempts.append({"source": "akshare", "ok": False, "error": str(e)})
        _record("kline", "akshare", False, str(e))
        logger.debug("akshare 日K 兜底也失败：%s", e)

    chain = " | ".join(a.get("error", "")[:80] for a in attempts if a.get("error"))
    return {
        "data": [],
        "trading_date": "",
        "elapsed_ms": int((time.perf_counter() - t0) * 1000),
        "provenance": _enrich(
            make_provenance(source="none", endpoint="kline", error=f"日K 数据暂不可用：{chain}"),
            attempts=list(attempts),
        ),
    }


# ────────────────────────────────────────────────────────────
# 五档盘口（AkShare 东财优先；东财传输断连/盘后空档时自动切 Sina 免费直连五档）
# ────────────────────────────────────────────────────────────
_BID_ASK_EM_FAIL_AT = 0.0
_BID_ASK_EM_BREAKER_S = 180.0


def get_bid_ask(code: str) -> dict:
    """五档盘口（akshare 优先，传输断连自动切换 Sina 免费直连五档，失败明确标注不伪造）。"""
    global _BID_ASK_EM_FAIL_AT
    raw = normalize_ticker(code)
    attempts: list[dict] = []
    t0 = time.perf_counter()
    em_err: Optional[Exception] = None
    skip_em = _BID_ASK_EM_FAIL_AT > 0 and (time.monotonic() - _BID_ASK_EM_FAIL_AT) < _BID_ASK_EM_BREAKER_S
    if not skip_em:
        try:
            import akshare as ak
            df = ak.stock_bid_ask_em(symbol=raw)
            if df is None or df.empty:
                raise ValueError("空数据")
            rec = {str(i): v for i, v in zip(df["item"], df["value"])}

            # 显式档位表：卖五→卖一（asks 降序）、买一→买五（bids 升序），标签给前端中文
            levels = [
                ("sell", 5, "卖五"), ("sell", 4, "卖四"), ("sell", 3, "卖三"),
                ("sell", 2, "卖二"), ("sell", 1, "卖一"),
                ("buy", 1, "买一"), ("buy", 2, "买二"), ("buy", 3, "买三"),
                ("buy", 4, "买四"), ("buy", 5, "买五"),
            ]

            def pick(side: str, i: int, label: str):
                p = rec.get(f"{side}_{i}")
                if p is None or str(p).strip() in ("-", ""):
                    return None
                v = rec.get(f"{side}_{i}_vol")
                if v is None or str(v).strip() in ("-", ""):
                    v = 0
                vol_shares = int(_f(v))
                return {
                    "label": label,
                    "price": _f(p),
                    "vol": vol_shares,
                    "lots": int(round(vol_shares / 100.0)),
                }

            entries = [pick(s, i, lab) for s, i, lab in levels]
            asks = [e for e in entries[:5] if e]
            bids = [e for e in entries[5:] if e]
            attempts.append({"source": "akshare", "ok": True})
            _record("book", "akshare", True)
            prov = make_provenance(source="akshare", endpoint="stock_bid_ask_em", raw_value=raw)
            return {
                "asks": asks, "bids": bids, "trading_date": _today(),
                "elapsed_ms": int((time.perf_counter() - t0) * 1000),
                "provenance": _enrich(prov, trading_date=_today(), attempts=list(attempts)),
            }
        except ValueError as e:
            attempts.append({"source": "akshare", "ok": False, "error": str(e)})
            _record("book", "akshare", False, str(e))
            return {
                "asks": [], "bids": [], "trading_date": "",
                "elapsed_ms": int((time.perf_counter() - t0) * 1000),
                "provenance": _enrich(
                    make_provenance(source="akshare", endpoint="stock_bid_ask_em", error=f"盘口暂不可用：{e}"),
                    attempts=list(attempts),
                ),
            }
        except Exception as e:  # noqa: BLE001
            _BID_ASK_EM_FAIL_AT = time.monotonic()
            em_err = e
            attempts.append({"source": "akshare", "ok": False, "error": str(e)})
            _record("book", "akshare", False, str(e))
            logger.debug("akshare 盘口失败，切换 Sina 直连五档：%s", e)

    try:
        sina_book = market_provider.sina_bid_ask(raw)
        attempts.append({"source": "sina", "ok": True})
        _record("book", "sina", True)
        t_day = sina_book.get("trading_date") or _today()
        return {
            "asks": sina_book["asks"],
            "bids": sina_book["bids"],
            "trading_date": t_day,
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            "provenance": _enrich(sina_book["provenance"], trading_date=t_day, attempts=list(attempts)),
        }
    except Exception as e2:  # noqa: BLE001
        attempts.append({"source": "sina", "ok": False, "error": str(e2)})
        _record("book", "sina", False, str(e2))
        hint = "（可能为非交易时段：盘口源在收盘后返回空档位）" if isinstance(em_err, TypeError) else ""
        return {
            "asks": [], "bids": [], "trading_date": "",
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            "provenance": _enrich(
                make_provenance(source="none", endpoint="bid_ask", error=f"盘口暂不可用{hint}：{em_err or e2}"),
                attempts=list(attempts),
            ),
        }


# ────────────────────────────────────────────────────────────
# 技术指标
# ────────────────────────────────────────────────────────────
def _compute_indicators_df(df: pd.DataFrame) -> List[dict]:
    """对日 K DataFrame 计算 MA/MACD/RSI/KDJ/BOLL，返回指标列表。

    df 需有列：close, high, low（中文或英文均可）。
    pandas-ta-classic 优先（必须在 DataFrame 上调 .ta）；缺失或样本不足则纯 pandas 兜底。
    """
    out: List[dict] = []
    close = pd.to_numeric(df["close"] if "close" in df else df.get("收盘"), errors="coerce").dropna()
    if close.empty:
        return out
    high = pd.to_numeric(df["high"] if "high" in df else df.get("最高", close), errors="coerce").reindex(close.index).fillna(close)
    low = pd.to_numeric(df["low"] if "low" in df else df.get("最低", close), errors="coerce").reindex(close.index).fillna(close)

    def _ma(n: int) -> float:
        s = close.tail(n)
        return _f(s.mean()) if len(s) >= n else 0.0

    ma5, ma20 = _ma(5), _ma(20)
    last_close = _f(close.iloc[-1]) if len(close) else 0.0

    # MA
    out.append({"name": "MA5", "value": f"{ma5:.2f}" if ma5 > 0 else "—", "signal": "多头" if (ma5 > 0 and last_close > ma5) else ("空头" if ma5 > 0 else "中性")})
    out.append({"name": "MA20", "value": f"{ma20:.2f}" if ma20 > 0 else "—", "signal": ("多头" if ma5 > ma20 else "空头") if (ma5 > 0 and ma20 > 0) else "中性"})

    macd_hist = prev_macd_hist = rsi_v = kdj_j = None
    try:
        import pandas_ta_classic as ta  # noqa: F401
        hldf = pd.DataFrame({"high": high, "low": low, "close": close})
        macd_df = hldf.ta.macd()
        if macd_df is not None and not macd_df.empty and "MACDh_12_26_9" in macd_df:
            last_h = macd_df["MACDh_12_26_9"].iloc[-1]
            if pd.notna(last_h):
                macd_hist = _f(last_h) * 2.0
                if len(macd_df) >= 2 and pd.notna(macd_df["MACDh_12_26_9"].iloc[-2]):
                    prev_macd_hist = _f(macd_df["MACDh_12_26_9"].iloc[-2]) * 2.0
        rsi_s = hldf.ta.rsi(length=14)
        if rsi_s is not None and len(rsi_s) and pd.notna(rsi_s.iloc[-1]):
            rsi_v = _f(rsi_s.iloc[-1])
        stoch = hldf.ta.stoch(k=9, d=3, smooth_k=3)
        if stoch is not None and not stoch.empty:
            k_col = "STOCHk_9_3_3" if "STOCHk_9_3_3" in stoch else "STOCHk_14_3_3"
            d_col = "STOCHd_9_3_3" if "STOCHd_9_3_3" in stoch else "STOCHd_14_3_3"
            if pd.notna(stoch.iloc[-1].get(k_col)) and pd.notna(stoch.iloc[-1].get(d_col)):
                _k = _f(stoch.iloc[-1].get(k_col))
                _d = _f(stoch.iloc[-1].get(d_col))
                kdj_j = 3 * _k - 2 * _d  # J = 3K - 2D
    except Exception as e:  # noqa: BLE001
        logger.debug("pandas-ta-classic 不可用，回退纯 pandas：%s", e)

    if macd_hist is None:
        ema12 = close.ewm(span=12, adjust=False).mean()
        ema26 = close.ewm(span=26, adjust=False).mean()
        dif = ema12 - ema26
        dea = dif.ewm(span=9, adjust=False).mean()
        hist_series = (dif - dea) * 2.0
        macd_hist = _f(hist_series.iloc[-1])
        if len(hist_series) >= 2:
            prev_macd_hist = _f(hist_series.iloc[-2])
    if rsi_v is None:
        delta = close.diff()
        gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
        loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
        if len(gain):
            g_last = _f(gain.iloc[-1])
            l_last = _f(loss.iloc[-1])
            if g_last == 0.0 and l_last == 0.0:
                rsi_v = 50.0
            elif l_last == 0.0:
                rsi_v = 100.0
            else:
                rsi_v = _f(100.0 - 100.0 / (1.0 + g_last / l_last))
        else:
            rsi_v = 50.0
    if kdj_j is None:
        low9 = low.rolling(9, min_periods=1).min()
        high9 = high.rolling(9, min_periods=1).max()
        denom = (high9 - low9).replace(0, float("nan"))
        rsv = ((close - low9) / denom * 100).fillna(50.0)
        k = rsv.ewm(com=2, adjust=False).mean()
        d = k.ewm(com=2, adjust=False).mean()
        kdj_j = _f((3 * k - 2 * d).iloc[-1]) if len(d) else 50.0

    # v1.6.0（审计 E2）：金叉/死叉判「交叉事件」（上一根柱值与当前柱值跨零）
    if prev_macd_hist is not None:
        macd_signal = (
            "金叉" if (macd_hist > 0 and prev_macd_hist <= 0)
            else "死叉" if (macd_hist < 0 and prev_macd_hist >= 0)
            else ("多头" if macd_hist > 0 else "空头")
        )
    else:
        macd_signal = "多头" if macd_hist > 0 else "空头"
    out.append({"name": "MACD", "value": f"{macd_hist:.2f}", "signal": macd_signal})
    out.append({"name": "RSI(14)", "value": f"{rsi_v:.1f}", "signal": "超买" if rsi_v >= 70 else ("超卖" if rsi_v <= 30 else "中性")})
    out.append({"name": "KDJ-J", "value": f"{kdj_j:.1f}", "signal": "超买" if kdj_j >= 90 else ("超卖" if kdj_j <= 10 else "中性")})

    try:
        mid = close.rolling(20).mean()
        std = close.rolling(20).std(ddof=0)
        up = mid + 2 * std
        lo = mid - 2 * std
        lc = last_close
        if len(mid) and not math.isnan(mid.iloc[-1]):
            mid_v = _f(mid.iloc[-1])
            up_v = _f(up.iloc[-1])
            lo_v = _f(lo.iloc[-1])
            sig = "超买" if lc > up_v else ("超卖" if lc < lo_v else ("多头" if lc > mid_v else ("空头" if lc < mid_v else "中性")))
            out.append({"name": "BOLL", "value": f"{mid_v:.2f}", "signal": sig})
    except Exception:  # noqa: BLE001
        out.append({"name": "BOLL", "value": "—", "signal": "中性"})

    return out


def get_indicators(code: str) -> dict:
    """技术指标汇总（基于近 120 日 K 线）。K 线来源在 provenance 透传。"""
    raw = normalize_ticker(code)
    try:
        kl = get_kline(code, n=120, adjust="qfq")
        data = kl.get("data") or []
        return compute_indicators_from_kline(code, data, kl)
    except Exception as e:  # noqa: BLE001
        logger.exception("get_indicators 失败")
        return {
            "data": [],
            "trading_date": "",
            "elapsed_ms": None,
            "provenance": _enrich(
                make_provenance(source="pandas-ta-classic", endpoint="ta", error=str(e)),
                attempts=[{"source": "kline", "ok": False, "error": str(e)}],
            ),
        }


def compute_indicators_from_kline(code: str, data: list[dict], kline_result: Optional[dict] = None) -> dict:
    """基于已取得的 K 线计算技术指标，避免研究链路重复抓取 K 线。"""
    raw = normalize_ticker(code)
    try:
        if len(data or []) < 20:
            raise ValueError("K 线数据不足")
        df = pd.DataFrame(data)
        out = _compute_indicators_df(df)
        kl = kline_result or {}
        kl_prov = kl.get("provenance", {}) or {}
        src = kl_prov.get("source", "local-kline")
        prov = make_provenance(
            source=f"pandas-ta-classic·{src}",
            endpoint="stock_zh_a_hist+ta",
            raw_value=raw,
            error=kl_prov.get("error"),
        )
        if kl_prov.get("note"):
            prov["note"] = kl_prov["note"]
        return {
            "data": out,
            "trading_date": kl.get("trading_date", ""),
            "elapsed_ms": kl.get("elapsed_ms"),
            "provenance": _enrich(
                prov,
                trading_date=kl.get("trading_date", ""),
                attempts=kl_prov.get("attempts"),
            ),
        }
    except Exception as e:  # noqa: BLE001
        logger.warning("compute_indicators_from_kline 失败：%s", e)
        return {
            "data": [],
            "trading_date": (kline_result or {}).get("trading_date", ""),
            "elapsed_ms": (kline_result or {}).get("elapsed_ms"),
            "provenance": _enrich(
                make_provenance(source="pandas-ta-classic", endpoint="ta", error=str(e)),
                attempts=[{"source": "kline", "ok": False, "error": str(e)}],
            ),
        }
