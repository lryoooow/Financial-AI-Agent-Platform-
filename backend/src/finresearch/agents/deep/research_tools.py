"""研究链路的 agent 工具层。

两条设计原则，都是从"数字零幻觉"和"报告不能变慢"倒推出来的：

1. **大块数据不进模型上下文。** prefetch_basics 取回的是 120 根 K 线、12 条新闻、多年财务
   序列——把这些倒给模型既会炸上下文，也给了它逐个数字复述（进而写错）的机会。所以工具把
   数据存进按 task_id 的进程内存储，只回一句紧凑摘要（"行情✓ 财务✓ 新闻12条"）。
   模型据此知道"数据齐了"，但从头到尾看不到原始数值——它结构上就没有伪造的素材。
   真正的数值由 compose_report 交给 report.py 的分段事实块机制，按段精确投喂。

2. **零重写。** research_node / market_node / report_node 本来就是接受 state、返回 dict 的
   async 函数，这里直接调用它们，不复制一行业务逻辑。行为必然与旧管线一致，
   连超时值、兜底策略、并发闸都原样继承。
   顺带还快了一点：旧图是 research → market 串行（add_edge），这里两者并行。

存储是进程内 dict，与 routes.py 的 _TASK_LLM 同一套路（家用单进程桌面应用）。
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Optional

from ...engine.tools_adapter import tool

from ...tools import facts as facts_mod
from ...tools.entity import to_market_ticker
from ...tools.industry import search_industry as _search_industry
from ...tools.news import search_news as _search_news
from .._utils import _timed_call, sanitize_err_text
from ..workers.entity_resolver import entity_node
from ..workers.market import market_node
from ..workers.report import _stream_push, _write_mode, report_node, summary_node
from ..workers.research import research_node
from ...engine.router import choose_route

# 行业估值取数超时：与 deep/tools.py 的 _T_INDUSTRY 对齐（实测并行冷启动 5-12s）
_T_INDUSTRY = 20.0

logger = logging.getLogger(__name__)

# 按 task_id 存放取数结果与成稿，避免它们流经模型上下文。
# v1.6.0（审计 E2）：FIFO→LRU —— 旧实现按插入序淘汰，仍在运行的任务槽位可能被后续
# 任务挤出（compose_report 读到空 → 前功尽弃）。现在命中即续命；且 routes.pipeline
# 在读取 draft_report 后会调用 clear_task 确定性释放槽位，双保险。
from collections import OrderedDict as _OrderedDict

_STORE: "dict[str, dict]" = _OrderedDict()
_STORE_CAP = 64


def _put(task_id: str, key: str, value: Any) -> None:
    slot = _STORE.setdefault(task_id, {})
    slot[key] = value
    _STORE.move_to_end(task_id)
    if len(_STORE) > _STORE_CAP:
        for k in list(_STORE.keys()):
            if len(_STORE) <= _STORE_CAP:
                break
            if k != task_id:
                _STORE.pop(k, None)


def get_stored(task_id: str, key: str, default=None):
    """供 routes 取回 draft_report / findings——它们从不流经模型。"""
    if task_id in _STORE:
        _STORE.move_to_end(task_id)
    return (_STORE.get(task_id) or {}).get(key, default)


def clear_task(task_id: str) -> None:
    _STORE.pop(task_id, None)


def _summarize_findings(fv: dict) -> str:
    """给模型看的紧凑摘要：只说"有没有、多少条"，不说具体数值。"""
    quote = fv.get("quote") or {}
    fins = fv.get("fins") or {}
    bits = []
    bits.append(f"行情{'✓' if facts_mod.quote_usable(quote) else '✗(取数失败)'}")
    years = len((fins.get("years") or []))
    bits.append(f"财务{'✓ %d期' % years if years else '✗(取数失败)'}")
    inds = fv.get("indicators") or []
    bits.append(f"技术指标{'✓ %d项' % len(inds) if inds else '✗'}")
    kline = fv.get("kline") or []
    bits.append(f"K线{'✓ %d根' % len(kline) if kline else '✗'}")
    news = (fv.get("news") or {}).get("items") if isinstance(fv.get("news"), dict) else fv.get("news")
    bits.append(f"新闻{'✓ %d条' % len(news) if news else '✗'}")
    web = fv.get("web") or {}
    web_items = web.get("items") if isinstance(web, dict) else web
    if fv.get("web_configured"):
        bits.append(f"联网搜索{'✓ %d条' % len(web_items) if web_items else '✗'}")
    else:
        bits.append("联网搜索✗(未配置)")
    return "、".join(bits)


def _emit_summary(state: dict, summary: str, *, header_only: bool = False) -> None:
    """把摘要快照作为 custom 事件推给前端，字段与旧路由发的 summary 事件逐字段一致。

    摘要是完整事实快照，不是模型 token —— 前端用替换语义渲染，重连/回放时不会重复 append。
    header_only（v1.8.0 单次流式）：只推标的头信息（名称/代码/现价），摘要正文随后由模型流式写出。
    """
    if not summary and not header_only:
        return
    quote = (state.get("facts") or {}).get("quote") or {}
    prof = (state.get("facts") or {}).get("profile") or {}
    usable = facts_mod.quote_usable(quote)
    # ticker 必须是带市场后缀的前端格式（600519.SH）：Workspace.tsx:183 直接拿 ev.ticker 当 code 用。
    # normalize_ticker 返回的是裸代码（600519），照发会让前端拿到错的标的格式。
    # v1.6.0（审计 B8）：行业链路的 normalized_ticker 是申万行业码（如 801735），
    # 无条件 to_market_ticker 会被错转成 801735.SZ。判据与 report.py 生成侧一致：
    # state.is_industry 显式标志优先，80 前缀（申万行业码段，A 股个股无 80 开头）兜底。
    raw = str(state.get("normalized_ticker") or state.get("code") or "")
    is_industry = bool(state.get("is_industry")) or raw.startswith("80")
    ticker = to_market_ticker(raw) if (raw and not is_industry and raw.isdigit() and len(raw) == 6) else raw
    _stream_push({
        "type": "research_summary",
        "text": "" if header_only else summary,
        "name": quote.get("name") or prof.get("name") or "",
        "ticker": ticker,
        "price": quote.get("price") if usable else None,
        "change": quote.get("change") if usable else None,
        "changePct": quote.get("changePct") if usable else None,
    })


def build_research_tools(
    task_id: str,
    template: str,
    llm_config: Optional[dict],
    profile: dict,
    write_mode: Optional[str] = None,
    query: str = "",
):
    """按任务构造工具（task_id / 模板 / 模型配置闭包进去，模型不用也不该传这些）。"""
    call_counts: dict[str, int] = {}

    @tool
    async def prefetch_basics(code: str) -> str:
        """取齐该标的做研究所需的全部基础数据：公司概况、财务指标、新闻、联网搜索、
        实时行情、K线、技术指标。

        这是研究的第一步，一次调用取全，内部并行，比逐个调快得多。
        返回的是数据清单摘要而非数值本身——数值会在生成报告时按段精确投喂，
        你不需要、也不应该逐个复述它们。

        某项显示 ✗ 表示该数据源本次取数失败，报告里对应部分会如实标注"数据不足"，
        不要用记忆或推算去补。

        Args:
            code: 标的代码，如 "600519.SH"；不确定就先用 resolve_entity 查。
        """
        if call_counts.get("prefetch_basics", 0) >= 2:
            return json.dumps({"error": "基础数据取数重试已达上限，请基于已有结果继续或结束任务。"}, ensure_ascii=False)
        call_counts["prefetch_basics"] = call_counts.get("prefetch_basics", 0) + 1
        _stream_push("正在识别标的与交易状态…")
        ent = await entity_node({"code": code})
        if ent.get("error"):
            return json.dumps({"error": str(ent["error"])}, ensure_ascii=False)
        norm = ent.get("normalized_ticker") or code
        state = {"code": code, "normalized_ticker": norm, "blocked_tools": choose_route(query, template).blocked_tools}

        _stream_push("正在并行拉取实时行情、K线与财务资讯…")
        r_task = asyncio.create_task(research_node(state))
        m_task = asyncio.create_task(market_node(state))
        try:
            done, pending = await asyncio.wait({r_task, m_task}, return_when=asyncio.FIRST_COMPLETED)
            if m_task in done and r_task in pending:
                m_preview = m_task.result()
                early_fv = facts_mod.normalize_findings(
                    ent.get("findings", []) + m_preview.get("findings", [])
                )
                _emit_summary(
                    {"code": code, "normalized_ticker": norm, "facts": early_fv},
                    "",
                    header_only=True,
                )
                _stream_push("✓ 实时行情与技术指标已就绪，正在获取财务指标与公开资讯…")
            elif r_task in done and m_task in pending:
                _stream_push("✓ 财务指标与公开资讯已就绪，正在获取实时行情与技术指标…")
            research_out, market_out = await asyncio.gather(r_task, m_task)
        except BaseException:
            for t in (r_task, m_task):
                if not t.done():
                    t.cancel()
            await asyncio.gather(r_task, m_task, return_exceptions=True)
            raise

        findings = (
            ent.get("findings", [])
            + research_out.get("findings", [])
            + market_out.get("findings", [])
        )
        fv = facts_mod.normalize_findings(findings)

        _put(task_id, "findings", findings)
        _put(task_id, "citations", research_out.get("citations", []))
        _put(task_id, "risk_flags", market_out.get("risk_flags", []))
        _put(task_id, "normalized_ticker", norm)
        _put(task_id, "data_as_of", (fv.get("quote") or {}).get("as_of") or "—（行情时点未获取）")
        _put(task_id, "facts", fv)
        _put(task_id, "timings", {
            **(research_out.get("timings") or {}),
            **(market_out.get("timings") or {}),
        })

        name = (fv.get("quote") or {}).get("name") or (fv.get("profile") or {}).get("name") or ""
        return f"{name or norm}（{norm}）数据已取回：{_summarize_findings(fv)}。可以生成报告了。"

    @tool
    async def prefetch_industry(industry_name: str, stock_code: str = "") -> str:
        """取某个行业的估值与资讯数据（申万行业估值 + 该行业相关新闻），可选同时取指定代表个股全量数据。

        个股研究请用 prefetch_basics；行业研究（如"研究光伏行业"）用本工具，支持同时传 stock_code
        以在同一报告中对该指定股票展开深度剖析。
        内部并行取数，返回数据清单摘要而非数值本身。

        某项标 ✗ 表示该数据源本次取数失败，报告对应部分会如实标注，不要用记忆去补。

        Args:
            industry_name: 行业名称，如 "光伏" / "半导体" / "白酒" / "人工智能"
            stock_code: 可选，指定联合分析的 A 股标的代码，如 "600519.SH"
        """
        if call_counts.get("prefetch_industry", 0) >= 2:
            return json.dumps({"error": "行业数据取数重试已达上限，请直接结束任务并说明数据源暂时不可用。"}, ensure_ascii=False)
        call_counts["prefetch_industry"] = call_counts.get("prefetch_industry", 0) + 1
        focus_raw = (stock_code or "").strip()
        if focus_raw:
            _stream_push(f"正在并行检索「{industry_name}」申万行业估值与指定个股（{focus_raw}）实盘数据…")
        else:
            _stream_push(f"正在检索「{industry_name}」申万行业估值与行业资讯…")

        async def industry_news():
            if "search_news" in choose_route(query, template).blocked_tools:
                return None, 0, "user_scope"
            return await _timed_call(_search_news, industry_name, timeout=6, label="industry_news", limit=10)

        async def _fetch_focus_stock(code_arg: str) -> Optional[dict]:
            if not code_arg:
                return None
            ent = await entity_node({"code": code_arg})
            if ent.get("error"):
                return {"error": str(ent["error"])}
            norm = ent.get("normalized_ticker") or code_arg
            st = {"code": code_arg, "normalized_ticker": norm, "blocked_tools": choose_route(query, "equity_deep").blocked_tools}
            r_out, m_out = await asyncio.gather(research_node(st), market_node(st))
            s_findings = ent.get("findings", []) + r_out.get("findings", []) + m_out.get("findings", [])
            return {
                "norm": norm,
                "findings": s_findings,
                "fv": facts_mod.normalize_findings(s_findings),
                "citations": r_out.get("citations", []),
                "risk_flags": m_out.get("risk_flags", []),
                "timings": {**(r_out.get("timings") or {}), **(m_out.get("timings") or {})},
            }

        iv_res, news_res, stock_bundle = await asyncio.gather(
            _timed_call(_search_industry, industry_name, 8, timeout=_T_INDUSTRY, label="industry_valuation"),
            industry_news(),
            _fetch_focus_stock(focus_raw),
        )
        iv, _iv_ms, iv_err = iv_res
        news, _news_ms, _news_err = news_res

        has_valid_stock = bool(stock_bundle and not stock_bundle.get("error") and stock_bundle.get("fv"))
        if (iv_err or not (iv and iv.get("items"))) and not has_valid_stock:
            # 区分两种失败，别把数据源挂了说成"行业名称不对"——那会让用户以为是自己输错。
            prov_err = (iv.get("provenance") or {}).get("error") if isinstance(iv, dict) else None
            source_failed = bool(iv_err) or bool(prov_err)
            if source_failed:
                safe_detail = sanitize_err_text(iv_err or prov_err)
                reason = f"数据源暂时不可用（{safe_detail}），请稍后重试"
            else:
                reason = f"未找到名为「{industry_name}」的行业，请换个说法（如「光伏」「半导体」「白酒」「人工智能」）"
            # v1.6.0（审计 E2）：结构化错误 —— 纯字符串会让前端 tool_call 状态显示成
            # 绿色 ok（stream._tool_failed 只认 JSON 里的 error 字段）。
            return json.dumps({"error": f"未能取到行业估值数据：{reason}。无法生成行业报告。"},
                              ensure_ascii=False)

        top = (iv.get("items") or [{}])[0] if isinstance(iv, dict) and iv.get("items") else {}
        matched_via = (iv or {}).get("matched_via") if isinstance(iv, dict) else None
        # 若经热门赛道映射命中（如「人工智能」→软件开发等），标题保留用户请求的赛道名，同时在事实块透明标注映射明细
        industry_display = industry_name if (matched_via or not top.get("name")) else str(top.get("name") or industry_name)
        news_items = (news or {}).get("items", []) if isinstance(news, dict) else []

        findings = []
        citations = []
        if iv and iv.get("items"):
            findings.append({
                "key": "industry",
                "title": "行业估值",
                "items": iv.get("items", []),
                "provenance": iv.get("provenance"),
            })
            src_name = "申万宏源研究" if ((iv.get("provenance") or {}).get("source") == "swsresearch") else "申万行业估值"
            citations.append({
                "title": f"[行业估值] {top.get('name', industry_display)} · {src_name}",
                "url": "sw_index_info",
                "date": str(top.get("as_of") or ""),
                "kind": "industry",
            })
        findings.append({
            "key": "news",
            "title": "行业资讯",
            "items": news_items,
            "provenance": (news or {}).get("provenance") if isinstance(news, dict) else None,
        })
        for n in news_items[:6]:
            citations.append({
                "title": "[行业资讯] " + n.get("title", ""),
                "url": n.get("url", ""),
                "date": n.get("time", ""),
                "kind": "news",
            })

        if has_valid_stock and stock_bundle:
            s_fv = stock_bundle["fv"]
            s_quote = s_fv.get("quote") or {}
            s_prof = s_fv.get("profile") or {}
            s_norm = stock_bundle["norm"]
            s_ticker = to_market_ticker(s_norm)
            s_name = str(s_quote.get("name") or s_prof.get("name") or s_ticker)
            s_news = s_fv.get("news") if isinstance(s_fv.get("news"), list) else ((s_fv.get("news") or {}).get("items") or [])
            merged_news = list(s_news or []) + [it for it in news_items if it not in (s_news or [])]
            fv = {
                **s_fv,
                "industry_valuation": iv if (iv and iv.get("items")) else {},
                "profile": {
                    **s_prof,
                    "name": s_name,
                    "industry": s_prof.get("industry") or s_quote.get("industry") or industry_display,
                },
                "news": merged_news[:14],
                "industry_news": news_items[:8],
            }
            findings = stock_bundle["findings"] + findings
            citations = list(stock_bundle.get("citations") or []) + citations
            risk_flags = list(stock_bundle.get("risk_flags") or [])
            data_as_of = str(s_quote.get("as_of") or top.get("as_of") or "")
            display_title = f"{industry_display} · {s_name}"
            _emit_summary(
                {
                    "code": s_ticker,
                    "normalized_ticker": s_norm,
                    "is_industry": False,
                    "facts": {
                        **fv,
                        "quote": {**s_quote, "name": display_title} if s_quote else {"name": display_title},
                    },
                },
                "",
                header_only=True,
            )
            _put(task_id, "findings", findings)
            _put(task_id, "facts", fv)
            _put(task_id, "citations", citations)
            _put(task_id, "risk_flags", risk_flags)
            _put(task_id, "normalized_ticker", top.get("code", "") or s_ticker)
            _put(task_id, "is_industry", True)
            _put(task_id, "industry_name", industry_display)
            _put(task_id, "focus_stock_code", s_ticker)
            _put(task_id, "focus_stock_name", s_name)
            _put(task_id, "data_as_of", data_as_of)
            _put(task_id, "timings", stock_bundle.get("timings") or {})
            n_ind = len((iv or {}).get("items") or [])
            return (
                f"{display_title}（{s_ticker}）数据已取回：命中 {n_ind} 个申万行业估值，"
                f"个股数据：{_summarize_findings(s_fv)}。可以生成报告了。"
            )

        # 纯行业模式：拼成 report_node 认得的 fv 形状
        fv = {
            "industry_valuation": iv,
            "profile": {"name": industry_display, "industry": industry_display},
            "news": news_items,
            "web": [],
            "quote": {},
            "fins": {"years": [], "rows": []},
            "indicators": [],
        }
        _emit_summary(
            {"normalized_ticker": top.get("code", ""), "is_industry": True, "facts": fv},
            "",
            header_only=True,
        )
        _put(task_id, "findings", findings)
        _put(task_id, "facts", fv)
        _put(task_id, "citations", citations)
        _put(task_id, "risk_flags", [])
        _put(task_id, "normalized_ticker", top.get("code", ""))
        _put(task_id, "is_industry", True)
        _put(task_id, "industry_name", industry_display)
        _put(task_id, "data_as_of", str(top.get("as_of") or ""))

        warn = "" if (iv.get("levels_ok") or 0) >= (iv.get("levels_total") or 0) else "（行业列表可能不完整）"
        n_ind = len(iv.get("items", []))
        return (
            f"{industry_display} 行业数据已取回：命中 {n_ind} 个申万行业估值、"
            f"新闻 {len(news_items)} 条{warn}。可以生成报告了。"
        )

    @tool
    async def compose_report() -> str:
        """基于 prefetch_basics 取回的数据生成研究报告。

        必须先调 prefetch_basics 再调本工具。
        报告各段由本工具按模板逐段撰写（每段只喂该段所需的事实，数据不足的段会如实标注
        "不展开"而不是编内容），你不需要自己写正文。
        返回生成结果摘要。
        """
        if call_counts.get("compose_report", 0) >= 2:
            return json.dumps({"error": "报告撰写调用次数已达上限，请直接结束任务。"}, ensure_ascii=False)
        call_counts["compose_report"] = call_counts.get("compose_report", 0) + 1
        stored = _STORE.get(task_id) or {}
        if not stored.get("findings"):
            return json.dumps({"error": "还没有数据，请先调用 prefetch_basics。"}, ensure_ascii=False)

        state = {
            "code": stored.get("normalized_ticker", ""),
            "normalized_ticker": stored.get("normalized_ticker", ""),
            "template": "industry" if stored.get("is_industry") else template,
            "query": query or "",
            "task_id": task_id,
            "profile": profile,
            "llm_config": llm_config,
            "findings": stored.get("findings", []),
            "facts": stored.get("facts", {}),
            "citations": stored.get("citations", []),
            "risk_flags": stored.get("risk_flags", []),
            "data_as_of": stored.get("data_as_of", ""),
            # 行业研究：告诉 report_node 别把行业代码（801735.SI）当个股过 to_market_ticker
            "is_industry": bool(stored.get("is_industry")),
            "industry_name": str(stored.get("industry_name") or ""),
            "focus_stock_code": str(stored.get("focus_stock_code") or ""),
            "focus_stock_name": str(stored.get("focus_stock_name") or ""),
            "write_mode": write_mode,
        }

        # 先跑 summary_node，再跑 report_node —— 复刻旧图的 summary → report 边，一步都不能省：
        # 1) 它让摘要在四段详细分析之前就产出（"降低首段等待时间"，见 summary_node docstring）；
        # 2) report_use_llm_summary=True 时摘要由 LLM 撰写，与四段口吻统一。
        # 只调 report_node 的话，它那句 `state.get("draft_summary") or _compose_summary_block(...)`
        # 会永远走规则模板——LLM 摘要这条路就被静默砍掉了，开关打开也没反应。
        stream_mode = _write_mode(state) == "stream"
        sum_out = await summary_node(state, announce=not stream_mode)
        state["draft_summary"] = sum_out.get("draft_summary", "")
        state["facts"] = sum_out.get("facts") or state["facts"]

        # 摘要快照推给前端：旧路由是在 updates 流里看到 summary 节点完成时发 summary 事件；
        # 现在 summary_node 跑在工具内部，updates 流看不见它，改用 custom 事件带出去。
        # v1.8.0：单次流式下只推标的头信息 —— 摘要正文由模型在同一条流里第一个写出，
        # 不再「规则摘要先跳出来、正文段落再慢慢等」。
        _emit_summary(state, sum_out.get("draft_summary", ""), header_only=stream_mode)

        out = await report_node(state)
        doc = out.get("draft_report")
        if not doc:
            return json.dumps({"error": "报告生成失败：未产出草稿。"}, ensure_ascii=False)

        _put(task_id, "draft_report", doc)
        _put(task_id, "timings", {
            **(stored.get("timings") or {}),
            **(sum_out.get("timings") or {}),
            **(out.get("timings") or {}),
        })

        secs = doc.get("sections") or []
        return (
            f"报告已生成：{doc.get('name', '')}（{doc.get('ticker', '')}），"
            f"共 {len(secs)} 段，数据时点 {doc.get('as_of', '')}。研究完成。"
        )

    return [prefetch_basics, prefetch_industry, compose_report]
