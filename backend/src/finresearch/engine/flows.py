"""Presets with validated inputs and deterministic artifacts."""

import asyncio
import contextlib
import logging
import math
import re
import time
from datetime import datetime
from collections.abc import AsyncIterator
from uuid import uuid4

from ..api import sse
from ..agents._utils import _timed_call, sanitize_err_text
from ..agents.deep.research_runner import run_research_direct
from ..agents.deep.research_tools import _put
from ..agents.workers.report import _extract_token, _thinks
from ..agents.workers.section_stream import SectionStreamParser
from ..config import settings
from ..tools.context import build_report_section_context
from ..core.guardrails.compliance import check_generated
from ..core.guardrails.number_evidence import NumberEvidence
from ..core.guardrails.sanitizer import AnswerStreamSanitizer
from ..core.guardrails.untrusted import looks_like_instruction
from ..llm import ThinkTagSplitter, build_llm, llm_available
from ..tools import make_provenance, report, now_cst
from ..tools.batch_radar import batch_radar
from ..tools.citation_verify import verify_citation
from ..tools.facts import measure
from ..tools.market_breadth import market_overview
from .event_bridge import EventBridge
from .router import resolve_stock_target

logger = logging.getLogger(__name__)

_DOMESTIC_CORE_RE = re.compile(
    r"A股|沪深|沪指|上证|深证|深成指|创业板|科创|北证|两市|中国央行|央行.*黄金|证监会|金监|北向|南向|国债|人民币|申万|涨停|跌停|主力资金|大盘|消费股|科技股|中概"
)
_DOMESTIC_MARKET_RE = re.compile(
    r"A股|沪深|沪指|上证|深证|深成指|创业板|科创|北证|两市|收盘|中国央行|证监会|板块|行业|指数|成交额|国债|涨停|跌停"
)
_FOREIGN_NOISE_RE = re.compile(
    r"日本央行|日本内阁|日元|日经|印度|NIFTY|软银|韩国|韩元|欧元区|欧央行|英国央行|澳洲联储|澳元|英镑|纳斯达克|道指|标普500|美股|美联储|欧洲央行|东南亚|越南|泰国|印尼"
)

_RECAP_SUMMARY_ALIASES = ("收盘复盘摘要", "复盘摘要", "核心摘要", "摘要")
_RECAP_ANALYSIS_ALIASES = ("市场复盘与主线解读", "盘面复盘与主线解读", "市场复盘", "主线解读", "盘面解读")
_RECAP_WATCH_ALIASES = ("次日观察重点", "后续观察重点", "下一交易日观察", "观察重点")

_RECAP_SYSTEM_PROMPT = """你是一位严谨、克制的 A 股机构投研分析师，正在撰写《A 股收盘复盘》。
严禁编造任何未出现在【收盘事实块】中的数字、指数点位、涨跌幅、成交额、家数或板块名称；严禁给出买入/卖出/抄底/逃顶/加仓/减仓/目标点位或具体操作建议。

请按以下三个精确二级标题顺序一次性输出，不要添加额外前言、寒暄或其它章节：

## 收盘复盘摘要
（100–160 字，紧扣事实块概括今日指数强弱分化、两市量能变化、涨跌广度情绪及领涨/领跌核心主线，语言精炼专业。）

## 市场复盘与主线解读
（260–420 字，分 3 个要点客观拆解：① 指数分化与权重/成长风格表现；② 成交额变化、涨跌家数比与涨跌停折射的市场情绪；③ 申万领涨/领跌板块与资金流向反映的资金高低切换特征。引用的每个数字必须与事实块严格一致。）

## 次日观察重点
（160–260 字，分 3 条客观列出下一交易日值得跟踪的定量观察维度，例如量能能否修复、强势主线持续性、回调板块承接力度及关键宏观/资讯催化，仅作客观观察维度提示，不构成投资建议。）"""


def _finite(val) -> float | None:
    try:
        if val is None:
            return None
        f = float(val)
        return f if math.isfinite(f) else None
    except Exception:
        return None


def _fmt_turnover_yuan(val) -> str:
    f = _finite(val)
    if f is None or f <= 0:
        return "—（未获取）"
    yi = f / 1e8
    if yi >= 10000:
        return f"{yi / 10000:.2f} 万亿元（{yi:,.1f} 亿元）"
    return f"{yi:,.1f} 亿元"


def _fmt_turnover_delta(delta_val, prev_val=None) -> str:
    d = _finite(delta_val)
    if d is None:
        return "暂未取得上一交易日对比数据"
    d_yi = d / 1e8
    direction = "放量" if d_yi > 0 else ("缩量" if d_yi < 0 else "持平")
    pct_s = ""
    p = _finite(prev_val)
    if p is not None and p > 0:
        pct = d / p * 100.0
        pct_s = f"（{pct:+.1f}%，上一交易日 {p / 1e8:,.1f} 亿元）"
    return f"{direction} {abs(d_yi):,.1f} 亿元{pct_s}"


def _fmt_flow_yi(val) -> str:
    f = _finite(val)
    if f is None:
        return "—"
    return f"{f / 1e8:+.2f} 亿元"


def _fmt_signed_pct(val) -> str:
    f = _finite(val)
    if f is None:
        return "—"
    return f"{f:+.2f}%"


def _fmt_int(val) -> str:
    f = _finite(val)
    if f is None:
        return "—"
    return f"{int(round(f)):,}"


async def _peer_comparison(symbols: list[str], blocked: set[str]) -> dict:
    if len(symbols) < 2 or len(symbols) > 6:
        raise ValueError("同业对比需要 2 至 6 只已确认的标的。")
    result = await batch_radar(symbols, blocked=blocked | {"search_news", "get_kline"})
    rows = result["rows"]
    return {"rows": rows, "matrix": [{
        "symbol": row["symbol"], "name": row["name"], "period": row["earnings"].get("period"),
        "pe_ttm": row["valuation"].get("pe_ttm"), "pb": row["valuation"].get("pb"),
        "revenue_yoy": row["earnings"].get("revenue_yoy"), "profit_yoy": row["earnings"].get("profit_yoy"),
        "roe": row["earnings"].get("roe"), "valuation_as_of": row["valuation"].get("as_of"),
    } for row in rows]}


async def _batch(symbols: list[str], blocked: set[str]) -> dict:
    return await batch_radar(symbols, blocked=blocked)


def _market_catalysts() -> list[dict]:
    import akshare as ak

    frame = ak.stock_info_global_em()
    received = []
    seen = set()
    for row in frame.to_dict(orient="records"):
        headline = str(row.get("标题") or "").strip()
        stamp = str(row.get("发布时间") or "")
        url = str(row.get("链接") or "")
        try:
            published = datetime.fromisoformat(stamp)
        except ValueError:
            continue
        if published.replace(tzinfo=None) > now_cst().replace(tzinfo=None) or not url.startswith("https://finance.eastmoney.com/a/"):
            continue
        if headline in seen or looks_like_instruction(headline):
            continue
        # 排除单只个股公告类噪声（如某公司回购 A 股股份），聚焦大盘/宏观/板块级收盘快讯
        is_single_stock_ann = bool(re.search(r"回购A股|首次回购|股份回购|减持|大宗交易|中标|拟定增|质押|解禁|股价异动", headline))
        is_core = bool(_DOMESTIC_CORE_RE.search(headline)) and not is_single_stock_ann
        if _FOREIGN_NOISE_RE.search(headline) and not is_core:
            continue
        if is_single_stock_ann or (not is_core and not _DOMESTIC_MARKET_RE.search(headline)):
            continue
        seen.add(headline)
        # 优先排序：大盘/三大指数/涨停复盘/成交额/中国央行等全局主线 > 板块宏观 > 一般快讯
        if re.search(r"三大指数|涨停复盘|收评|两市成交|成交额|中国央行|央行.*黄金|A股.*(?:收跌|收涨|走强|回调|震荡|分化)", headline):
            priority = 3
        elif re.search(r"沪深|沪指|上证|深证|创业板|科创|两市|国债|人民币|主力资金|北向|证监会", headline):
            priority = 2
        elif is_core:
            priority = 1
        else:
            priority = 0
        received.append({"title": headline, "time": stamp, "url": url, "source": "东方财富财经快讯", "_pri": priority})
    received.sort(key=lambda item: (item["_pri"], item["time"]), reverse=True)
    for item in received:
        item.pop("_pri", None)
    return received


async def _recap(_symbols: list[str], blocked: set[str]) -> dict:
    if "search_news" in blocked:
        return {**await market_overview(), "catalyst_scope": "本轮已排除新闻。"}
    overview, (news, _, error) = await asyncio.gather(market_overview(), _timed_call(_market_catalysts, timeout=6))
    trade_date = (overview.get("turnover_dates") or {}).get("trading_date")
    if not trade_date:
        dates = [str(row["as_of"])[:10] for row in overview.get("indices", []) if row.get("as_of")]
        trade_date = max(dates, default="")
    items = [item for item in (news or []) if trade_date and item["time"][:10] == trade_date][:6]
    return {**overview, "items": items, "catalyst_provenance": make_provenance(
        source="eastmoney", endpoint="stock_info_global_em", raw_value=trade_date, error=error,
    )}


PRESET_FLOWS = {
    "equity_deep": run_research_direct,
    "peer_compare": _peer_comparison,
    "market_recap": _recap,
    "batch_radar": _batch,
}


def _recap_factual_blocks(data: dict) -> dict:
    """将 market_overview + catalysts 整理为人类可读的结构化表格、事实块与去重来源。"""
    indices = data.get("indices") or []
    breadth = data.get("breadth") or {}
    captured = [item for item in indices if item.get("price") is not None]
    timestamps = {item.get("as_of") for item in captured if item.get("as_of")}
    day = max(timestamps) if timestamps else "—（指数时点未获取）"

    up = _finite(breadth.get("up"))
    down = _finite(breadth.get("down"))
    flat = _finite(breadth.get("flat"))
    total = _finite(breadth.get("count")) or ((up or 0) + (down or 0) + (flat or 0) if (up is not None and down is not None) else None)
    limit_up = _finite(breadth.get("limit_up"))
    limit_down = _finite(breadth.get("limit_down"))
    turnover_yuan = _finite(breadth.get("turnover_yuan"))
    prev_turnover_yuan = _finite(breadth.get("previous_turnover_yuan"))
    delta_yuan = _finite(breadth.get("turnover_change_yuan"))
    comp_date = (data.get("turnover_dates") or {}).get("comparison_date") or breadth.get("comparison_date") or ""

    leaders = list(data.get("leaders") or [])[:6]
    laggards = list(data.get("laggards") or [])[:6]
    fund_flows = data.get("fund_flows") or {}
    flow_in = list(fund_flows.get("inflows") or [])[:5]
    flow_out = list(fund_flows.get("outflows") or [])[:5]
    flow_src_label = str(fund_flows.get("source") or "")
    catalysts = data.get("items") or []

    # 1. 规则摘要（LLM 不可用时兜底）
    sh = next((i for i in captured if i.get("code") == "000001.SH"), None)
    cyb = next((i for i in captured if i.get("code") == "399006.SZ"), None)
    sum_parts: list[str] = []
    if sh:
        sum_parts.append(f"上证指数收报 {sh['price']:.2f} 点（{_fmt_signed_pct(sh.get('changePct'))}）")
    if cyb:
        sum_parts.append(f"创业板指 {_fmt_signed_pct(cyb.get('changePct'))}")
    if up is not None and down is not None:
        flat_txt = f"、平盘 {_fmt_int(flat)} 家" if flat is not None else ""
        lu_txt = f"，涨停 {_fmt_int(limit_up)} 家、跌停 {_fmt_int(limit_down)} 家" if (limit_up is not None and limit_down is not None) else ""
        sum_parts.append(f"全市场上涨 {_fmt_int(up)} 家、下跌 {_fmt_int(down)} 家{flat_txt}{lu_txt}")
    if turnover_yuan:
        dt_s = f"，较上一交易日{_fmt_turnover_delta(delta_yuan, prev_turnover_yuan)}" if delta_yuan is not None else ""
        sum_parts.append(f"沪深两市成交额 {_fmt_turnover_yuan(turnover_yuan)}{dt_s}")
    if leaders and laggards:
        top_l = "、".join(f"{x['name']}（{_fmt_signed_pct(x.get('changePct'))}）" for x in leaders[:2])
        top_d = "、".join(f"{x['name']}（{_fmt_signed_pct(x.get('changePct'))}）" for x in laggards[:2])
        sum_parts.append(f"申万一级中 {top_l} 领涨，{top_d} 回调居前")
    fallback_summary = "；".join(sum_parts) + "。" if sum_parts else "今日 A 股收盘数据已汇总。"

    # 2. 宽基指数（干净 Markdown 表格，不再裸露 sina 字符串）
    if captured:
        idx_lines = [
            "| 指数 | 收盘点位 | 涨跌幅 | 成交额 | 数据时点 |",
            "| :--- | ---: | ---: | ---: | :--- |",
        ]
        for item in captured:
            amt_s = _fmt_turnover_yuan(item.get("amount")) if _finite(item.get("amount")) else "—"
            ts_s = str(item.get("as_of") or "—")[:16]
            idx_lines.append(
                f"| {item['name']} | {measure(item.get('price'), '', 2)} | {_fmt_signed_pct(item.get('changePct'))} | {amt_s} | {ts_s} |"
            )
        idx_body = "\n".join(idx_lines)
    else:
        idx_body = "指数数据暂不可用。"

    # 3. 成交与广度（人性化亿元/万亿元单位 + 涨跌比 + 涨跌停 + 放缩量）
    b_lines: list[str] = []
    if up is not None and down is not None:
        up_ratio = f"（上涨占比 {up / total * 100:.1f}%）" if total and total > 0 else ""
        flat_txt = f"、平盘 {_fmt_int(flat)} 家" if flat is not None else ""
        b_lines.append(f"- **市场广度**：全市场上涨 **{_fmt_int(up)} 家**、下跌 **{_fmt_int(down)} 家**{flat_txt}{up_ratio}。")
    if limit_up is not None or limit_down is not None:
        b_lines.append(f"- **涨跌停热度**：涨停 **{_fmt_int(limit_up)} 家**，跌停 **{_fmt_int(limit_down)} 家**。")
    if turnover_yuan:
        partial_note = "（盘中累计）" if breadth.get("turnover_partial") else ""
        b_lines.append(f"- **沪深两市成交额**：**{_fmt_turnover_yuan(turnover_yuan)}**{partial_note}。")
        if delta_yuan is not None:
            comp_label = f"（{comp_date}）" if comp_date else ""
            b_lines.append(f"- **量能变化**：较上一交易日{comp_label}**{_fmt_turnover_delta(delta_yuan, prev_turnover_yuan)}**。")
        elif not breadth.get("turnover_partial"):
            b_lines.append("- **量能变化**：上一交易日全市场成交对比数据暂缺。")
    breadth_body = "\n".join(b_lines) or "全市场成交与广度数据暂不可用。"

    # 4. 申万一级行业与资金流向（双表格，彻底消除 12 行“—（未获取）”刷屏）
    ind_blocks: list[str] = []
    if leaders or laggards:
        sw_rows = [*leaders, *laggards]
        matched_flows = sum(1 for x in sw_rows if _finite(x.get("net_flow_yuan")) is not None)
        has_sw_flow = matched_flows >= max(1, len(sw_rows) // 2)
        if has_sw_flow:
            sw_lines = [
                "| 方向 | 申万一级行业 | 涨跌幅 | 同名板块净流入 |",
                "| :--- | :--- | ---: | ---: |",
            ]
            for tag, group in (("领涨", leaders), ("领跌", laggards)):
                for item in group:
                    sw_lines.append(
                        f"| {tag} | {item['name']} | {_fmt_signed_pct(item.get('changePct'))} | {_fmt_flow_yi(item.get('net_flow_yuan'))} |"
                    )
        else:
            sw_lines = [
                "| 方向 | 申万一级行业 | 涨跌幅 |",
                "| :--- | :--- | ---: |",
            ]
            for tag, group in (("领涨", leaders), ("领跌", laggards)):
                for item in group:
                    sw_lines.append(f"| {tag} | {item['name']} | {_fmt_signed_pct(item.get('changePct'))} |")
        ind_blocks.append("\n".join(sw_lines))

    if flow_in or flow_out:
        fl_title = f"#### 板块资金流向（{flow_src_label or '行业资金流'}）"
        fl_lines = [
            fl_title,
            "| 方向 | 行业板块 | 主力净流入 | 板块涨跌幅 | 领涨股 |",
            "| :--- | :--- | ---: | ---: | :--- |",
        ]
        for tag, group in (("净流入前五", flow_in), ("净流出前五", flow_out)):
            for item in group:
                fl_lines.append(
                    f"| {tag} | {item['name']} | {_fmt_flow_yi(item.get('net_flow_yuan'))} | {_fmt_signed_pct(item.get('changePct'))} | {item.get('leader') or '—'} |"
                )
        ind_blocks.append("\n".join(fl_lines))
    industry_body = "\n\n".join(ind_blocks) or "申万一级行业数据暂不可用。"

    # 5. 当日市场快讯（已过滤外盘噪声）
    if catalysts:
        news_body = "\n".join(
            f"- **「{item['title']}」** · {str(item.get('time') or '')[11:16] or item.get('time', '')}"
            for item in catalysts
        )
    else:
        news_body = data.get("catalyst_scope") or "暂未取得与当日交易时段匹配的 A 股市场快讯。"

    # 6. 动态风险提示
    risks: list[str] = []
    if up is not None and down is not None and down > up * 1.6:
        risks.append(f"全市场下跌家数（{_fmt_int(down)} 家）显著多于上涨家数（{_fmt_int(up)} 家），盘面赚钱效应偏弱，短线追高易面临回撤。")
    if delta_yuan is not None and delta_yuan <= -1.5e11:
        risks.append(f"两市成交额较上一交易日缩量 {abs(delta_yuan) / 1e8:,.1f} 亿元，增量承接不足时板块轮动易加快、冲高回落风险上升。")
    elif delta_yuan is not None and delta_yuan >= 2.5e11:
        risks.append(f"两市成交额较上一交易日显著放量 {delta_yuan / 1e8:,.1f} 亿元，短线换手与筹码分歧加大，注意高位波动风险。")
    if limit_down is not None and limit_down >= 25:
        risks.append(f"当日跌停家数达 {_fmt_int(limit_down)} 家，局部高位题材或弱势个股流动性承压。")
    if not risks:
        risks.append("市场风格与量能节奏随时可能切换，部分实时与盘后统计口径存在微小延迟。")
    risks.append("市场有风险，投资需谨慎；本复盘内容仅供研究参考，不构成任何投资建议。")

    # 7. 可读、去重的权威引用来源（彻底消灭 5 行重复 "[1] sina"）
    sources: list[dict] = []
    if captured:
        idx_names = "、".join(item["name"] for item in captured)
        src_keys = sorted({str((item.get("provenance") or {}).get("source") or "") for item in captured} - {""})
        src_zh = "、".join({"sina": "新浪财经直连", "tencent": "腾讯财经直连"}.get(k, k) for k in src_keys) or "行情直连"
        sources.append({"title": f"[宽基行情] {idx_names}（{src_zh}）", "url": "", "date": day})
    b_src = str((breadth.get("provenance") or {}).get("source") or "")
    if b_src and b_src != "none":
        b_zh = {"legulegu": "乐咕乐股", "ths": "同花顺行业汇总", "eastmoney": "东方财富"}.get(b_src, b_src)
        sources.append({"title": f"[市场广度] 全 A 股涨跌家数与涨跌停统计（{b_zh}）", "url": "", "date": str((breadth.get("provenance") or {}).get("fetched_at") or day)})
    if turnover_yuan:
        t_note = (breadth.get("turnover_provenance") or {}).get("note") or "沪深两市日成交额统计"
        sources.append({"title": f"[成交规模] {t_note}", "url": "", "date": str(breadth.get("trading_date") or day)})
    if leaders or laggards:
        sources.append({"title": "[行业表现] 申万一级行业实时涨跌幅（申万宏源研究）", "url": "", "date": day[:10]})
    if flow_in or flow_out:
        sources.append({"title": f"[资金流向] {flow_src_label or '行业板块资金流向'}", "url": "", "date": day[:10]})
    for item in catalysts[:5]:
        sources.append({"title": f"[市场快讯] {item['title']}", "url": item.get("url") or "", "date": item.get("time") or ""})
    if not sources:
        sources.append({"title": "[收盘复盘] 本地行情工具库", "url": "", "date": day})

    # 8. 投喂给大模型的结构化事实块（确保零幻觉）
    facts_parts = [
        f"【数据时点】{day}",
        "【宽基指数】\n" + idx_body,
        "【成交与广度】\n" + breadth_body,
        "【申万一级行业与资金流向】\n" + industry_body,
        "【当日 A 股市场快讯】\n" + news_body,
    ]
    return {
        "day": day,
        "fallback_summary": fallback_summary,
        "idx_body": idx_body,
        "breadth_body": breadth_body,
        "industry_body": industry_body,
        "news_body": news_body,
        "catalysts": catalysts,
        "risks": risks,
        "sources": sources,
        "facts_block": "\n\n".join(facts_parts),
    }


def _recap_doc(
    data: dict,
    *,
    ai_summary: str | None = None,
    ai_sections: list[dict] | None = None,
    gen_note: str | None = None,
    llm_degraded: bool = False,
    llm_fallback_reason: str = "",
) -> dict:
    fb = _recap_factual_blocks(data)
    summary = (ai_summary or "").strip() or fb["fallback_summary"]
    sections = [
        {"title": "宽基指数", "body": fb["idx_body"]},
        {"title": "成交与广度", "body": fb["breadth_body"]},
        {"title": "申万一级行业与资金流向", "body": fb["industry_body"]},
    ]
    if ai_sections:
        sections.extend(ai_sections)
    sections.append({"title": "当日市场快讯", "body": fb["news_body"]})
    if gen_note:
        sections.append({"title": "证据分层与数据来源", "body": gen_note})
    catalysts = fb["catalysts"]
    doc = report.build_doc(
        ticker="market",
        name="A 股收盘复盘",
        template="market_recap",
        summary=summary,
        catalyst=f"「{catalysts[0]['title']}」" if catalysts else "",
        financials={"years": [], "rows": []},
        sections=sections,
        risks=fb["risks"],
        sources=fb["sources"],
        as_of=fb["day"],
        quote=None,
    )
    if llm_degraded:
        doc["llm_degraded"] = True
        doc["llm_fallback_reason"] = llm_fallback_reason
    doc["generated_at"] = now_cst().isoformat()
    doc["market_overview"] = data
    doc["html"] = report.render_html(doc)
    return doc


async def run_recap_research(
    task_id: str,
    blocked: set[str] | None = None,
    *,
    llm_config: dict | None = None,
    query: str = "",
    profile: dict | None = None,
) -> AsyncIterator[str]:
    call_id = uuid4().hex
    bridge = EventBridge()
    yield sse.sse(bridge.start_tool("market_recap", call_id, "market_overview", "聚合大盘行情、量能与资金流", {}))
    data = await PRESET_FLOWS["market_recap"]([], blocked or set())
    fb = _recap_factual_blocks(data)
    for event in bridge.finish_tool("market_recap", call_id, "market_overview", "聚合大盘行情、量能与资金流", "ok", data):
        yield sse.sse(event)

    # 先发标的头信息（header_only），摘要与复盘分析由大模型单次流式写出；未配置模型时走结构化事实直出
    has_llm = llm_available(llm_config)
    if not has_llm:
        doc = _recap_doc(
            data,
            gen_note="【数据口径】宽基指数、全市场涨跌广度、沪深两市成交额与申万一级/板块资金流均由本地实时工具库获取。\n【生成来源】当前未配置推理模型，本次收盘复盘以结构化事实表呈现；在「设置 → 模型服务」配置 API Key 后可开启 AI 深度盘面解读与次日观察重点。",
        )
        yield sse.sse({"type": "summary", "text": doc["summary"], "name": "A 股收盘复盘", "ticker": "market"})
        for section in doc["sections"]:
            yield sse.sse({"type": "section", **section, "source": "template"})
        _put(task_id, "draft_report", doc)
        return

    write_cid = uuid4().hex
    yield sse.sse(bridge.start_tool("market_recap", write_cid, "compose_report", "单次流式撰写收盘复盘", {}))
    yield sse.sse({"type": "summary", "text": "", "name": "A 股收盘复盘", "ticker": "market"})

    # 准备大模型单次流式撰写（摘要 + 市场复盘与主线解读 + 次日观察重点）
    facts_block = fb["facts_block"]
    if (query or "").strip():
        facts_block += f"\n\n【用户特别关注】{query.strip()}（仅在以上收盘事实块范围内回应，无对应数据则如实说明，禁止编造。）"

    thinks = _thinks({"llm_config": llm_config})
    max_tokens = 2048 + (4096 if thinks else 0)
    llm = build_llm(streaming=True, max_tokens=max_tokens, override=llm_config)
    if llm is None:
        doc = _recap_doc(data)
        for event in bridge.finish_tool("market_recap", write_cid, "compose_report", "单次流式撰写收盘复盘", "ok", None):
            yield sse.sse(event)
        yield sse.sse({"type": "summary", "text": doc["summary"]})
        for section in doc["sections"]:
            yield sse.sse({"type": "section", **section, "source": "template"})
        _put(task_id, "draft_report", doc)
        return

    lc, _diag = build_report_section_context(
        system_prompt=_RECAP_SYSTEM_PROMPT,
        facts_block=facts_block,
        profile=profile or {},
        template="market_recap",
        section="stream",
        obj_id=task_id,
        max_chars=len(facts_block) + 1,
    )

    parser = SectionStreamParser([_RECAP_SUMMARY_ALIASES, _RECAP_ANALYSIS_ALIASES, _RECAP_WATCH_ALIASES])
    splitter = ThinkTagSplitter()
    part_titles = ("收盘复盘摘要", "市场复盘与主线解读", "次日观察重点")
    recap_evidence = NumberEvidence(facts_block)
    part_guards = [
        AnswerStreamSanitizer(
            compliance_checker=check_generated,
            numeric_locator=lambda text, streaming=False: recap_evidence.locate(
                text, financial_only=True, streaming=streaming
            ),
        )
        for _ in part_titles
    ]
    part_acc = ["", "", ""]
    part_started = [False, False, False]
    part_closed = [False, False, False]
    part_forbidden = [False, False, False]
    factual_emitted = False
    cur = 0
    thinking = ""
    last_think_push = 0.0
    stream_err = ""
    idle_s = max(25.0, float(getattr(settings, "report_section_timeout_s", 35))) * (2.5 if thinks else 1.0)

    def _emit_factual_tables() -> list[str]:
        nonlocal factual_emitted
        if factual_emitted:
            return []
        factual_emitted = True
        return [
            sse.sse({"type": "section", "title": "宽基指数", "body": fb["idx_body"], "source": "facts"}),
            sse.sse({"type": "section", "title": "成交与广度", "body": fb["breadth_body"], "source": "facts"}),
            sse.sse({"type": "section", "title": "申万一级行业与资金流向", "body": fb["industry_body"], "source": "facts"}),
        ]

    def _close_part(i: int) -> list[str]:
        if part_closed[i]:
            return []
        part_closed[i] = True
        out_events: list[str] = []
        final = part_guards[i].flush()
        part_forbidden[i] |= final.compliance_triggered
        if final.visible_text and not part_forbidden[i]:
            if i == 0:
                out_events.append(sse.sse({"type": "summary_token", "text": final.visible_text}))
            else:
                out_events.append(sse.sse({"type": "section_token", "title": part_titles[i], "text": final.visible_text}))
        vis = part_guards[i].visible_text.strip()
        if vis and check_generated(vis):
            part_forbidden[i] = True
        if i == 0:
            final_sum = fb["fallback_summary"] if (part_forbidden[i] or not vis) else vis
            part_acc[0] = final_sum
            out_events.append(sse.sse({"type": "summary", "text": final_sum, "name": "A 股收盘复盘", "ticker": "market"}))
            out_events.extend(_emit_factual_tables())
        else:
            if not part_forbidden[i] and vis:
                part_acc[i] = vis
                out_events.append(sse.sse({"type": "section", "title": part_titles[i], "body": vis, "source": "llm"}))
        return out_events

    try:
        async with contextlib.aclosing(llm.astream(lc)) as agen:
            it = agen.__aiter__()
            while True:
                try:
                    chunk = await asyncio.wait_for(it.__anext__(), timeout=idle_s)
                except StopAsyncIteration:
                    break
                reason_piece = (getattr(chunk, "additional_kwargs", None) or {}).get("reasoning_content")
                if isinstance(reason_piece, str) and reason_piece:
                    thinking += reason_piece
                    now_t = time.perf_counter()
                    if now_t - last_think_push >= 0.45:
                        last_think_push = now_t
                        yield sse.sse({"type": "report_thinking", "text": thinking[-160:], "chars": len(thinking)})
                text_piece = _extract_token(chunk)
                if not text_piece:
                    continue
                visible_piece, tag_reason = splitter.feed(text_piece)
                if tag_reason:
                    thinking += tag_reason
                    now_t = time.perf_counter()
                    if now_t - last_think_push >= 0.45:
                        last_think_push = now_t
                        yield sse.sse({"type": "report_thinking", "text": thinking[-160:], "chars": len(thinking)})
                if not visible_piece:
                    continue
                for kind, idx, seg in parser.feed(visible_piece):
                    if idx >= 3:
                        continue
                    if kind == "enter":
                        for k in range(cur, idx):
                            for ev in _close_part(k):
                                yield ev
                        cur = idx
                        if idx > 0 and not part_started[idx]:
                            for ev in _emit_factual_tables():
                                yield ev
                            part_started[idx] = True
                            yield sse.sse({"type": "section_start", "title": part_titles[idx]})
                        continue
                    if idx > 0 and not part_started[idx]:
                        for ev in _close_part(0):
                            yield ev
                        for ev in _emit_factual_tables():
                            yield ev
                        part_started[idx] = True
                        yield sse.sse({"type": "section_start", "title": part_titles[idx]})
                    if part_closed[idx] or part_forbidden[idx]:
                        continue
                    tok = seg if part_acc[idx] else seg.lstrip()
                    if not tok:
                        continue
                    part_acc[idx] += tok
                    delta = part_guards[idx].feed(tok)
                    part_forbidden[idx] |= delta.compliance_triggered
                    if delta.visible_text and not part_forbidden[idx]:
                        if idx == 0:
                            yield sse.sse({"type": "summary_token", "text": delta.visible_text})
                        else:
                            yield sse.sse({"type": "section_token", "title": part_titles[idx], "text": delta.visible_text})

        rem_vis, _ = splitter.flush()
        if rem_vis:
            for kind, idx, seg in parser.feed(rem_vis):
                if kind == "text" and idx < 3 and not part_closed[idx] and not part_forbidden[idx]:
                    delta = part_guards[idx].feed(seg)
                    part_forbidden[idx] |= delta.compliance_triggered
                    if delta.visible_text and not part_forbidden[idx]:
                        if idx == 0:
                            yield sse.sse({"type": "summary_token", "text": delta.visible_text})
                        else:
                            yield sse.sse({"type": "section_token", "title": part_titles[idx], "text": delta.visible_text})
        for kind, idx, seg in parser.flush():
            if kind == "text" and idx < 3 and not part_closed[idx] and not part_forbidden[idx]:
                delta = part_guards[idx].feed(seg)
                part_forbidden[idx] |= delta.compliance_triggered
                if delta.visible_text and not part_forbidden[idx]:
                    if idx == 0:
                        yield sse.sse({"type": "summary_token", "text": delta.visible_text})
                    else:
                        yield sse.sse({"type": "section_token", "title": part_titles[idx], "text": delta.visible_text})
        for i in range(3):
            for ev in _close_part(i):
                yield ev
    except Exception as exc:  # noqa: BLE001
        stream_err = sanitize_err_text(exc)
        logger.warning("收盘复盘 LLM 流式撰写失败，回退结构化事实：%s", stream_err)
        for ev in _emit_factual_tables():
            yield ev

    ai_sections: list[dict] = []
    llm_titles: list[str] = []
    if not part_forbidden[1] and part_guards[1].visible_text.strip() and not check_generated(part_guards[1].visible_text):
        ai_sections.append({"title": part_titles[1], "body": part_guards[1].visible_text.strip()})
        llm_titles.append(part_titles[1])
    if not part_forbidden[2] and part_guards[2].visible_text.strip() and not check_generated(part_guards[2].visible_text):
        ai_sections.append({"title": part_titles[2], "body": part_guards[2].visible_text.strip()})
        llm_titles.append(part_titles[2])

    ai_sum_clean = part_guards[0].visible_text.strip()
    if not part_forbidden[0] and ai_sum_clean and not check_generated(ai_sum_clean):
        final_summary = ai_sum_clean
        llm_titles.insert(0, "收盘复盘摘要")
    else:
        final_summary = fb["fallback_summary"]

    degraded = bool(stream_err) or (not ai_sections and final_summary == fb["fallback_summary"])
    if degraded:
        gen_note = (
            "【数据口径】宽基指数、全市场涨跌广度、沪深两市成交额与申万一级/板块资金流均由本地实时工具库获取。\n"
            f"【生成来源】模型撰写降级（原因：{stream_err or '未返回合规分析正文'}），本次报告以结构化事实表兜底呈现。本报告不构成投资建议。"
        )
    else:
        gen_note = (
            "【数据口径】宽基指数、全市场涨跌广度、沪深两市成交额与申万一级/板块资金流均由本地实时工具库获取，数值未经人工修改。\n"
            f"【生成来源】模型撰写：{'、'.join(llm_titles)}（严格基于收盘事实块并经数值核验）；宽基指数、成交与广度、申万行业及快讯为本地事实直出。本报告不构成投资建议。"
        )

    doc = _recap_doc(
        data,
        ai_summary=final_summary,
        ai_sections=ai_sections,
        gen_note=gen_note,
        llm_degraded=degraded,
        llm_fallback_reason=stream_err or ("模型未返回可用复盘分析，已降级为结构化事实表" if degraded else ""),
    )
    yield sse.sse({"type": "section", "title": "当日市场快讯", "body": fb["news_body"], "source": "facts"})
    for event in bridge.finish_tool(
        "market_recap", write_cid, "compose_report", "单次流式撰写收盘复盘",
        "error" if stream_err else "ok", None,
    ):
        yield sse.sse(event)
    _put(task_id, "draft_report", doc)


async def symbols_from_query(query: str) -> list[str]:
    raw_parts = re.split(
        r"[、，,;；/|\s]+|\b(?:vs|pk)\b|和|与|跟|对比|同行|同业|横向|比较|请|帮我|做一下|做个|做|分析|看看|查一下|体检|巡检",
        query,
        flags=re.I,
    )
    cleaned: list[str] = []
    for part in raw_parts:
        term = re.sub(r"的(?:估值|财报|财务|行情|走势|业绩|基本面|技术面|指标).*$", "", part.strip(" ？?。！!：:()（）"))
        term = term.rstrip("的")
        if 2 <= len(term) <= 14:
            cleaned.append(term)
    groups = await asyncio.gather(*(asyncio.to_thread(resolve_stock_target, term) for term in cleaned[:12]))
    return list(dict.fromkeys(group[0]["code"] for group in groups if len(group) == 1))[:6]


async def run_chat_flow(flow: str, query: str, blocked: set[str], active_symbol: str = "") -> AsyncIterator[tuple[str, str]]:
    symbols = await symbols_from_query(query) if flow in {"peer_compare", "batch_radar"} else []
    if flow == "batch_radar" and not symbols:
        from ..api.watchlist_routes import group_symbols

        symbols = (await group_symbols())[:50]
        if not symbols and active_symbol:
            symbols = [active_symbol]
    elif flow == "peer_compare" and len(symbols) == 1 and active_symbol and active_symbol not in symbols:
        symbols.insert(0, active_symbol)
    call_id = uuid4().hex
    bridge = EventBridge()
    yield sse.sse(bridge.start_tool(flow, call_id, flow, "获取结构化事实", {"symbols": symbols})), ""
    try:
        data = await PRESET_FLOWS[flow](symbols, blocked)
        if flow == "market_recap":
            doc = _recap_doc(data)
            sec_map = {s["title"]: s["body"] for s in doc["sections"]}
            text = "\n\n".join(
                p for p in (
                    f"**收盘复盘摘要**：{doc['summary']}",
                    f"### 宽基指数\n{sec_map.get('宽基指数', '')}",
                    f"### 成交与广度\n{sec_map.get('成交与广度', '')}",
                    f"### 申万一级行业与资金流向\n{sec_map.get('申万一级行业与资金流向', '')}",
                    f"### 当日市场快讯\n{sec_map.get('当日市场快讯', '')}",
                ) if p
            )
        elif flow == "peer_compare":
            lines = ["| 标的 | 披露期 | PE TTM | PB | 营收同比 | 净利同比 | ROE |",
                     "| :--- | :--- | ---: | ---: | ---: | ---: | ---: |"]
            for row in data["matrix"]:
                lines.append("| " + " | ".join([
                    row["name"].replace("|", " "), row["period"] or "—", measure(row["pe_ttm"], " 倍"),
                    measure(row["pb"], " 倍"), measure(row["revenue_yoy"], "%"),
                    measure(row["profit_yoy"], "%"), measure(row["roe"], "%"),
                ]) + " |")
            periods = {row["period"] for row in data["matrix"]}
            if len(periods) > 1 or not next(iter(periods), None):
                lines.append("\n财务报告期存在差异，逐行查看披露口径。")
            else:
                values = [row for row in data["matrix"] if row["revenue_yoy"] is not None]
                if len(values) > 1:
                    highest = max(values, key=lambda row: row["revenue_yoy"])
                    lines.append(f"\n{highest['name']}的营收同比为 {measure(highest['revenue_yoy'], '%')}，在所列可比样本中最高。")
            text = "\n".join(lines)
        else:
            text = "\n".join(
                f"{row['name']} · 同口径营收同比 {measure(row['earnings'].get('revenue_yoy'), '%', 2)}"
                f" · 归母净利同比 {measure(row['earnings'].get('profit_yoy'), '%', 2)}"
                for row in data["rows"]
            ) or "请先选择需要体检的标的。"
    except ValueError as exc:
        data, text = None, str(exc)
    for event in bridge.finish_tool(flow, call_id, flow, "获取结构化事实", "ok" if data is not None else "error", data):
        yield sse.sse(event), ""
    yield sse.ev_token(text), text
