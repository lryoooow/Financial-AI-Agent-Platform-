"""行业维度数据（申万一级/二级/三级行业估值）。

数据源策略（根因修复：消除对 legulegu.com 单点依赖导致的 HTTP 504 / 20s 超时）：
1. 主源：申万宏源研究官方指数分析接口（www.swsresearch.com，JSON，冷启动三层合计 ~0.6s，
   返回最新交易日全部 31 个一级 + 131 个二级 + 336 个三级行业，含 PE / PB / 股息率 / 涨跌幅 / 换手率）。
2. 备源：乐咕乐股单页 HTML（legulegu.com，带 180s 熔断器，单次快失败，不再用 AkShare 重复打同一失效页）。
3. 查询匹配：支持去除“行业/板块/赛道/领域/概念”等通用后缀，并对常见热门赛道（人工智能、新能源汽车、
   创新药、算力、券商等）提供透明的申万官方子行业映射，绝不编造任何估值数字。
"""

from __future__ import annotations

import datetime as dt
import logging
import math
import re
import threading
import time as _time
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional

from . import make_provenance, now_cst
from ..cache import slow_cache

logger = logging.getLogger(__name__)

_LEVELS = (
    ("申万一级", "sw_index_first_info"),
    ("申万二级", "sw_index_second_info"),
    ("申万三级", "sw_index_third_info"),
)
_LEGU_DIV_MAP = {
    "sw_index_first_info": ("申万一级", "level1Items"),
    "sw_index_second_info": ("申万二级", "level2Items"),
    "sw_index_third_info": ("申万三级", "level3Items"),
}
_SWS_LEVEL_MAP = {
    "sw_index_first_info": ("申万一级", "一级行业"),
    "sw_index_second_info": ("申万二级", "二级行业"),
    "sw_index_third_info": ("申万三级", "三级行业"),
}
_SW_LOCK = threading.Lock()
_LEGU_LOCK = threading.Lock()
_SWS_URL = "https://www.swsresearch.com/institute-sw/api/index_analysis/index_analysis_report/"
_LEGU_URL = "https://legulegu.com/stockdata/sw-industry-overview"
_LEGU_FAIL_AT = 0.0
_LEGU_BREAKER_S = 180.0

_SUFFIX_RE = re.compile(r"(?:产业链|行业|板块|赛道|领域|概念|主题)+$")

# 常见 A 股热门赛道 → 申万官方细分行业透明映射（仅用于字面无直接命中时，数字仍 100% 来自申万实盘估值）
_INDUSTRY_ALIASES: dict[str, tuple[str, ...]] = {
    "人工智能": ("软件开发", "IT服务", "计算机设备", "通信设备", "半导体", "垂直应用软件"),
    "AI": ("软件开发", "IT服务", "计算机设备", "通信设备", "半导体", "垂直应用软件"),
    "大模型": ("软件开发", "IT服务", "计算机设备", "通信设备", "半导体"),
    "AIGC": ("软件开发", "IT服务", "游戏", "广告营销", "计算机设备"),
    "算力": ("通信设备", "计算机设备", "半导体", "IT服务", "元件"),
    "光模块": ("通信设备", "光学光电子", "元件"),
    "数据中心": ("IT服务", "通信设备", "计算机设备", "其他电源设备"),
    "新能源汽车": ("乘用车", "汽车零部件", "锂电池", "电池", "电机"),
    "新能源车": ("乘用车", "汽车零部件", "锂电池", "电池", "电机"),
    "电动车": ("乘用车", "汽车零部件", "锂电池", "电池", "电机"),
    "新能源": ("光伏设备", "风电设备", "电池", "电网设备", "电力设备"),
    "储能": ("电池", "锂电池", "光伏设备", "电网设备", "其他电源设备"),
    "锂电": ("电池", "锂电池", "电池化学品", "能源金属"),
    "创新药": ("化学制药", "生物制品", "医疗服务", "医疗器械"),
    "生物医药": ("生物制品", "化学制药", "医药生物", "医疗服务"),
    "芯片": ("半导体", "数字芯片设计", "模拟芯片设计", "集成电路封测", "半导体设备"),
    "集成电路": ("半导体", "数字芯片设计", "模拟芯片设计", "集成电路封测", "半导体设备"),
    "券商": ("证券",),
    "低空经济": ("航空装备", "国防军工", "通用设备"),
    "无人机": ("航空装备", "国防军工", "通用设备"),
    "人形机器人": ("机器人", "自动化设备", "电机", "机械设备"),
    "具身智能": ("机器人", "自动化设备", "电机", "软件开发"),
    "大消费": ("食品饮料", "家用电器", "社会服务", "商贸零售", "美容护理"),
    "消费": ("食品饮料", "家用电器", "社会服务", "商贸零售", "美容护理"),
    "硬科技": ("半导体", "电子", "计算机", "通信", "国防军工"),
    "科技": ("电子", "计算机", "通信", "半导体"),
    "红利": ("银行", "煤炭", "电力", "石油石化", "交通运输"),
    "高股息": ("银行", "煤炭", "电力", "石油石化", "交通运输"),
}


def _parse_legu_div(soup, div_id: str, level_name: str) -> list[dict]:
    container = soup.find(name="div", attrs={"id": div_id})
    if container is None:
        return []
    code_raw = container.find_all(name="div", attrs={"class": "lg-industries-item-chinese-title"})
    name_raw = container.find_all(name="div", attrs={"class": "lg-industries-item-number"})
    value_raw = container.find_all(name="div", attrs={"class": "lg-sw-industries-item-value"})
    n = min(len(code_raw), len(name_raw), len(value_raw))
    out: list[dict] = []
    for idx in range(n):
        c_item = code_raw[idx]
        n_item = name_raw[idx]
        v_item = value_raw[idx]
        code = _s(c_item.get_text())
        n_text = _s(n_item.get_text())
        name = n_text.split("(", 1)[0].strip() if "(" in n_text else n_text
        num_str = n_text.split("(", 1)[1].split(")", 1)[0] if "(" in n_text and ")" in n_text else "0"
        parent = ""
        span = n_item.find("span")
        if span is not None:
            sp_txt = _s(span.get_text()).strip("[]（）() ")
            parent = sp_txt.split("(", 1)[0].split("（", 1)[0].strip("[]（）() ")
        vals = [s.get_text().strip() for s in v_item.find_all("span", attrs={"class": "value"})]
        out.append({
            "level": level_name,
            "code": code,
            "name": name,
            "parent": parent,
            "constituents": _i(num_str),
            "pe_static": _f(vals[0] if len(vals) > 0 else None),
            "pe_ttm": _f(vals[1] if len(vals) > 1 else None),
            "pb": _f(vals[2] if len(vals) > 2 else None),
            "dividend_yield": _f(vals[3] if len(vals) > 3 else None),
        })
    return out


def _parse_sws_rows(rows: list[dict], level_name: str, latest_date: str) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for item in rows or []:
        if latest_date and str(item.get("bargaindate") or "")[:10] != latest_date:
            continue
        code = _s(item.get("swindexcode"))
        name = _s(item.get("swindexname"))
        if not code or not name or code in seen:
            continue
        seen.add(code)
        full_code = code if code.endswith(".SI") else f"{code}.SI"
        out.append({
            "level": level_name,
            "code": full_code,
            "name": name,
            "parent": "",
            "constituents": 0,
            "pe_static": None,
            "pe_ttm": _f(item.get("pe")),
            "pb": _f(item.get("pb")),
            "dividend_yield": _f(item.get("dp")),
            "change_pct": _f(item.get("markup")),
            "turnover_rate": _f(item.get("turnoverrate")),
            "as_of": latest_date,
        })
    return out


def _fetch_sws_level(
    session,
    index_type: str,
    start_date: str,
    end_date: str,
    headers: dict,
    timeout: float = 7.0,
) -> list[dict]:
    results: list[dict] = []
    page = 1
    while page <= 4:
        params = {
            "page": str(page),
            "page_size": "500",
            "index_type": index_type,
            "start_date": start_date,
            "end_date": end_date,
            "type": "DAY",
            "swindexcode": "all",
        }
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="Unverified HTTPS request")
            resp = session.get(_SWS_URL, params=params, headers=headers, timeout=timeout, verify=False)
        resp.raise_for_status()
        data = (resp.json() or {}).get("data") or {}
        batch = data.get("results") or []
        results.extend(batch)
        total = int(data.get("count") or 0)
        if not batch or len(results) >= total or len(batch) < 500:
            break
        page += 1
    return results


def _populate_all_levels_from_sws() -> bool:
    """直连申万宏源研究官方 API 拉取申万一级/二级/三级最新交易日全表并写入缓存（冷启动 ~0.6s）。"""
    import requests
    from .market_provider import configure_market_network

    with _SW_LOCK:
        if all(slow_cache.get(f"sw_industry:{fn}") is not None for _, fn in _LEVELS):
            return True
        configure_market_network()
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
        }
        today = now_cst().date()
        start_21 = (today - dt.timedelta(days=21)).isoformat()
        end_d = today.isoformat()
        try:
            with requests.Session() as sess:
                l1_raw = _fetch_sws_level(sess, "一级行业", start_21, end_d, headers)
                dates = sorted({str(x.get("bargaindate") or "")[:10] for x in l1_raw if x.get("bargaindate")})
                if not dates:
                    return False
                latest = dates[-1]
                l1_rows = _parse_sws_rows(l1_raw, "申万一级", latest)
                if not l1_rows:
                    return False
                slow_cache.set("sw_industry:sw_index_first_info", l1_rows, ttl=1800)

                def _fetch_sub(fn_name: str, lv_name: str, sws_type: str) -> tuple[str, list[dict]]:
                    with requests.Session() as sub_sess:
                        raw = _fetch_sws_level(sub_sess, sws_type, latest, latest, headers)
                    return fn_name, _parse_sws_rows(raw, lv_name, latest)

                ok_count = 1
                sub_jobs = (
                    ("sw_index_second_info", "申万二级", "二级行业"),
                    ("sw_index_third_info", "申万三级", "三级行业"),
                )
                with ThreadPoolExecutor(max_workers=2) as pool:
                    futs = [pool.submit(_fetch_sub, *job) for job in sub_jobs]
                    for fut in as_completed(futs):
                        try:
                            fn_name, parsed = fut.result()
                            if parsed:
                                slow_cache.set(f"sw_industry:{fn_name}", parsed, ttl=1800)
                                ok_count += 1
                        except Exception as sub_err:  # noqa: BLE001
                            logger.warning("申万官方子层级拉取失败：%s", sub_err)
                slow_cache.set("sw_industry:source", "swsresearch", ttl=1800)
                return ok_count == len(_LEVELS)
        except Exception as e:  # noqa: BLE001
            logger.warning("申万宏源官方行业估值直连失败，准备回退：%s", e)
            return False


def _populate_all_levels_from_legu(retries: int = 0) -> bool:
    """备用源：单次请求拉取乐咕乐股申万一级/二级/三级全表并写入缓存（带 180s 熔断器，防 504 拖死）。"""
    global _LEGU_FAIL_AT
    import requests
    from bs4 import BeautifulSoup
    from .market_provider import configure_market_network

    if _time.monotonic() - _LEGU_FAIL_AT < _LEGU_BREAKER_S:
        return False

    with _LEGU_LOCK:
        if all(slow_cache.get(f"sw_industry:{fn}") is not None for _, fn in _LEVELS):
            return True
        if _time.monotonic() - _LEGU_FAIL_AT < _LEGU_BREAKER_S:
            return False
        configure_market_network()
        html_text = ""
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/114.0.0.0 Safari/537.36"
            ),
        }
        for attempt in range(retries + 1):
            try:
                resp = requests.get(_LEGU_URL, headers=headers, timeout=5)
                if resp.status_code >= 500:
                    _LEGU_FAIL_AT = _time.monotonic()
                    logger.warning("乐咕乐股申万行业页返回 HTTP %d，熔断 %ds", resp.status_code, int(_LEGU_BREAKER_S))
                    return False
                resp.raise_for_status()
                html_text = resp.text
                if "level1Items" in html_text and "level2Items" in html_text and "level3Items" in html_text:
                    break
            except Exception as e:  # noqa: BLE001
                logger.debug("申万行业乐咕备用尝试 %d 失败：%s", attempt + 1, e)
                _LEGU_FAIL_AT = _time.monotonic()
                if attempt < retries:
                    _time.sleep(0.3)
        if not html_text:
            _LEGU_FAIL_AT = _time.monotonic()
            return False
        soup = BeautifulSoup(html_text, features="lxml")
        ok_count = 0
        for fn_name, (lv_name, div_id) in _LEGU_DIV_MAP.items():
            parsed = _parse_legu_div(soup, div_id, lv_name)
            if parsed:
                slow_cache.set(f"sw_industry:{fn_name}", parsed, ttl=1800)
                ok_count += 1
        if ok_count:
            slow_cache.set("sw_industry:source", "legulegu", ttl=1800)
        return ok_count == len(_LEVELS)


def _rows(level_name: str, fn_name: str, retries: int = 1) -> list:
    """取单个层级的全部行业行。整表按层级缓存——同一次研究里多次搜索共享。"""
    cache_key = f"sw_industry:{fn_name}"
    cached = slow_cache.get(cache_key)
    if cached is not None:
        return cached

    import akshare as ak

    if getattr(ak, "__file__", None):
        # 真实运行态：主源申万官方 API (~0.6s) → 备源乐咕单页 (熔断快失败)；
        # 严禁再回落到 ak.sw_index_*_info（底层打同一失效的 legulegu.com，会把 504 放大成 20s 超时）。
        try:
            _populate_all_levels_from_sws()
            cached = slow_cache.get(cache_key)
            if cached is not None:
                return cached
        except Exception as e:  # noqa: BLE001
            logger.debug("申万官方全表拉取异常：%s", e)

        try:
            _populate_all_levels_from_legu(retries=0)
            cached = slow_cache.get(cache_key)
            if cached is not None:
                return cached
        except Exception as e:  # noqa: BLE001
            logger.debug("乐咕备用拉取异常：%s", e)

        raise ValueError(f"{level_name} 数据源暂不可用（申万官方与乐咕备用均未返回数据）")

    last_err: Optional[Exception] = None
    df = None
    for attempt in range(retries + 1):
        try:
            with _LEGU_LOCK:
                cached = slow_cache.get(cache_key)
                if cached is not None:
                    return cached
                df = getattr(ak, fn_name)()
            if df is not None and not df.empty:
                break
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt < retries:
                _time.sleep(0.4)
    if df is None or df.empty:
        raise ValueError(f"{level_name} 未返回数据" + (f"：{last_err}" if last_err else ""))
    out = []
    for _, r in df.iterrows():
        out.append({
            "level": level_name,
            "code": _s(r.get("行业代码")),
            "name": _s(r.get("行业名称")),
            "parent": _s(r.get("上级行业")),
            "constituents": _i(r.get("成份个数")),
            "pe_static": _f(r.get("静态市盈率")),
            "pe_ttm": _f(r.get("TTM(滚动)市盈率")),
            "pb": _f(r.get("市净率")),
            "dividend_yield": _f(r.get("静态股息率")),
        })
    slow_cache.set(cache_key, out, ttl=1800)
    return out


def _s(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and not math.isfinite(v):
        return ""
    s = str(v).strip()
    return "" if s.lower() in ("nan", "none", "<na>") else s


def _i(v) -> int:
    f = _f(v)
    return int(f) if f is not None else 0


def _f(v) -> Optional[float]:
    try:
        if v is None:
            return None
        f = float(v)
        return f if math.isfinite(f) else None  # NaN / Inf → None，不要塞进 JSON
    except (TypeError, ValueError):
        return None


def _normalize_industry_query(q: str) -> str:
    stripped = _SUFFIX_RE.sub("", q).strip()
    return stripped or q


def _resolve_alias_terms(q: str, q_norm: str) -> tuple[str, ...]:
    for cand in (q, q_norm, q.upper(), q_norm.upper()):
        if cand in _INDUSTRY_ALIASES:
            return _INDUSTRY_ALIASES[cand]
    # 部分包含匹配：如 "AI算力" / "人工智能应用" 命中 "人工智能" 或 "算力"
    for key, targets in _INDUSTRY_ALIASES.items():
        if len(key) >= 2 and (key in q or key in q.upper()):
            return targets
    return ()


def search_industry(name: str, limit: int = 8) -> dict:
    """按名称搜行业（申万一级/二级/三级全搜），返回匹配行业及其估值。

    子串匹配：搜"光伏"能同时命中二级"光伏设备"与三级"光伏发电"，由调用方挑。
    热门赛道映射：搜"人工智能"/"新能源汽车"/"创新药"等非申万字面词时，透明映射到对应申万官方子行业。
    """
    q = (name or "").strip()
    if not q:
        return {
            "items": [],
            "provenance": make_provenance(source="swsresearch", endpoint="sw_index_info", error="空查询"),
        }

    all_rows: list[dict] = []
    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=len(_LEVELS)) as pool:
        futures = {pool.submit(_rows, ln, fn): ln for ln, fn in _LEVELS}
        for fut in as_completed(futures):
            level_name = futures[fut]
            try:
                all_rows.extend(fut.result())
            except Exception as e:  # noqa: BLE001
                logger.info("%s 取数失败：%s", level_name, e)
                errors.append(f"{level_name}: {e}")

    order = {"申万三级": 0, "申万二级": 1, "申万一级": 2}
    q_norm = _normalize_industry_query(q)
    matched_via = ""

    hits = [row for row in all_rows if q in row["name"]]
    if not hits and q_norm != q:
        hits = [row for row in all_rows if q_norm in row["name"]]

    if hits:
        hits.sort(key=lambda h: (order.get(h["level"], 9), -(h["constituents"] or 0)))
    else:
        alias_terms = _resolve_alias_terms(q, q_norm)
        if alias_terms:
            seen_keys: set[tuple[str, str]] = set()
            ranked: list[tuple[int, int, int, int, dict]] = []
            # 映射主题优先精确命中目标子行业，再按申万二级 > 三级 > 一级排序
            alias_level_order = {"申万二级": 0, "申万三级": 1, "申万一级": 2}
            for term_idx, term in enumerate(alias_terms):
                for row in all_rows:
                    rname = row["name"]
                    if term in rname:
                        key = (row.get("level", ""), row.get("code", "") or rname)
                        if key in seen_keys:
                            continue
                        seen_keys.add(key)
                        exact_rank = 0 if rname.rstrip("ⅡⅢ") == term else 1
                        ranked.append((term_idx, exact_rank, alias_level_order.get(row["level"], 9), -(row["constituents"] or 0), row))
            ranked.sort(key=lambda t: (t[0], t[1], t[2], t[3]))
            hits = [item[4] for item in ranked]
            if hits:
                matched_via = "、".join(dict.fromkeys(h["name"] for h in hits[:4]))

    err = None
    if errors:
        missing = "、".join(e.split(":")[0] for e in errors)
        err = f"部分层级取数失败（{missing}），结果可能不完整：{'; '.join(errors)[:160]}"

    source = slow_cache.get("sw_industry:source") or "swsresearch"
    raw_val = f"{q} -> {matched_via}" if matched_via else q
    out = {
        "items": hits[: max(1, int(limit))],
        "levels_ok": len(_LEVELS) - len(errors),
        "levels_total": len(_LEVELS),
        "provenance": make_provenance(
            source=source, endpoint="sw_index_info", raw_value=raw_val, error=err
        ),
    }
    if matched_via:
        out["matched_via"] = matched_via
        out["requested_query"] = q
    return out


def list_industries(level: str = "申万一级") -> dict:
    """列出某层级的全部行业（用于"有哪些行业"这类问题）。"""
    match = next((x for x in _LEVELS if x[0] == level), None)
    if match is None:
        return {
            "items": [],
            "provenance": make_provenance(
                source="swsresearch", endpoint="sw_index_info", raw_value=level,
                error=f"未知层级 {level}，可选：{'/'.join(x[0] for x in _LEVELS)}",
            ),
        }
    try:
        rows = _rows(*match)
        source = slow_cache.get("sw_industry:source") or "swsresearch"
        return {
            "items": rows,
            "provenance": make_provenance(source=source, endpoint=match[1], raw_value=level),
        }
    except Exception as e:  # noqa: BLE001
        return {
            "items": [],
            "provenance": make_provenance(
                source="swsresearch", endpoint=match[1], raw_value=level, error=str(e)
            ),
        }
