"""report 节点：分析师级研报组装 + 模板驱动的多段 LLM 撰写 + Jinja2 渲染。

铁律（从注释落到执行点，每条都有对应测试）：
1. 数字只能引用事实块，本文件任何字符串拼接都不得凭空捏造价位/增速/比率。
   - MA10 缺失时不用相邻均线插值伪造。
   - 快照不可用（price 缺失或 provenance.error）⇒ 价位/涨跌幅/估值倍数一律 facts.MISSING。
     逐字段判零不够：失败快照的 changePct=0.0 会以"涨跌幅 0.00%"混进事实块，
     而 system prompt 又命令模型"严格引用事实块"——等于指挥模型写编造值。
2. 数据缺失时诚实降级：不展开就是不展开，不一边标"未展开"一边输出整段正文；
   零数据套话（"行业景气度受宏观经济、政策导向共同影响"）一律删除。
3. 合规禁用词：check_generated 只检测 → 命中即停流并回退规则模板（v1.6.0 注释对齐：
   实际流程没有「重写一次」环节，旧注释与实现不符）。盲替换已废弃（会污染引文、
   产生"不建议建议关注（偏多）"）。引文永不 sanitize。
4. 可溯源：证据分层栏按各段**实际**生成来源（llm/template/insufficient/error）如实声明。

模板驱动：SECTION_SPECS 按 equity_deep/industry/earnings/risk 给出不同栏目集合与顺序；
每段只构造本段所需字段的事实块（估值段看不到新闻，行业段看不到 KDJ），
v1.7.0 起各段经 _llm_section 真流式**并行撰写**（并发闸 _LLM_GATE=2，段间零依赖）；
规则模板作为 LLM 不可用/超时/429/校验失败的回退。
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import html as html_lib
import logging
import re
import time
from dataclasses import dataclass
from typing import Callable, List, Optional

from ...config import settings
from ...llm import (
    ThinkTagSplitter,
    build_llm,
    is_reasoning_model,
    llm_available,
    reasoning_effort_of,
    strip_think,
)
from ...tools import facts, report as report_tool
from ...tools.context import build_report_section_context, finalize_diag
from ...tools.entity import to_market_ticker
from ...core.guardrails.number_evidence import NumberEvidence, metric_values
from ...core.guardrails.compliance import check_generated
from ...core.guardrails.sanitizer import AnswerStreamSanitizer
from ...core.guardrails.untrusted import looks_like_instruction
from .._utils import sanitize_err_text
from ..prompts import (
    FORBIDDEN_VERBS,
    SECTION_TASK,
    SUMMARY_FACTS_TEMPLATE,
    SUMMARY_HEADING,
    SUMMARY_STREAM_TASK,
    SUMMARY_USER_TEMPLATE,
    report_stream_system_prompt,
    section_system_prompt,
    summary_system_prompt,
)
from ..state import ResearchState

logger = logging.getLogger(__name__)

# 行情来源中文名（证据分层栏动态生成来源描述，替代硬编码"东方财富主源"）
_SRC_LABELS = {
    "sina": "新浪（Sina 直连）",
    "tencent": "腾讯（Tencent 直连）",
    "eastmoney-direct": "东方财富（直连）",
    "eastmoney_search": "东方财富搜索（国内直连）",
    "serper": "Serper（Google 搜索）",
    "akshare": "AkShare（东方财富）",
    "swsresearch": "申万宏源研究（官方直连）",
    "legulegu": "乐咕乐股（申万估值）",
    "ths": "同花顺（行业汇总）",
}

# v1.7.0：四段并行·并发 2（用户决策，见 config.report_llm_concurrency 决策史）——
# 本闸从"串行时代形同虚设的护栏"恢复为真正的分段限流器（同时在飞 ≤2，防家用 key/
# 中转站成片 429），兼作全链路护栏（对话/摘要同时跑时共用）。
# getattr 兜底值与 config 实际默认对齐（2 并发 / 30s 超时）。
_LLM_GATE = asyncio.Semaphore(max(1, int(getattr(settings, "report_llm_concurrency", 2))))
_SECTION_TIMEOUT = float(getattr(settings, "report_section_timeout_s", 30.0))
# v1.6.5：思考型模型的超时倍率。30s 是普通模型单段预算；思维链端点首段 CoT 常态
# 40-120s（CoT 不流式时首字节前全程静默），30s 必超时 → 四段成片回退模板，
# 用户看到的是"又慢又全是模板"。×6（180s）为 high 档 + 慢中转的实测余量。
_REASONING_TIMEOUT_FACTOR = 6.0


def _thinks(state: dict) -> bool:
    """该任务的模型是否思考型：显式选了思考档位，或模型名命中推理模式。

    模型名口径与 build_llm._resolve 一致（override.model 回落 settings.llm_model）——
    中转站模型名（如 relay-gpt-high）不命中模式时，靠显式档位兜住分档。
    """
    cfg = state.get("llm_config") or {}
    model_name = str(
        (cfg.get("model") or "").strip() or getattr(settings, "llm_model", "") or ""
    )
    return bool(reasoning_effort_of(cfg)) or is_reasoning_model(model_name)


async def _invoke(llm, messages, timeout: float | None = None) -> str:
    """带并发闸与超时的单次 LLM 调用；统一抽取 content（含 content-block 列表形态）。"""
    async with _LLM_GATE:
        resp = await asyncio.wait_for(
            llm.ainvoke(messages),
            timeout=_SECTION_TIMEOUT if timeout is None else timeout,
        )
    text = resp.content if hasattr(resp, "content") else str(resp)
    if isinstance(text, list):  # 部分模型返回 content block 列表
        text = "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in text)
    return str(text)


def _extract_token(chunk) -> str:
    """从 astream 的增量 chunk 抽出文本 token（兼容 str / content-block 列表两种形态）。"""
    content = getattr(chunk, "content", None)
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
    return str(content)


# ────────────────────────────────────────────────────────────
# 合规自检：只检测，不盲替换（替代旧 _sanitize）
# ────────────────────────────────────────────────────────────
# v1.7.1：研究确定性编排（agents/deep/research_runner.py）不经 LangGraph 运行工具，
# 没有 get_stream_writer 可用 —— 由调用方在 contextvar 里挂一个事件槽（asyncio 任务与
# gather 子任务会复制当前 context，并行分段同样可达）。未挂槽时走 LangGraph custom 流。
PUSH_SINK: contextvars.ContextVar[Optional[Callable[[dict], None]]] = contextvars.ContextVar(
    "report_push_sink", default=None
)


def _stream_push(msg) -> None:
    """推送进度到 SSE 流（优先 PUSH_SINK；否则 langgraph get_stream_writer 写 custom 事件；
    两者都没有时 noop）。

    解决根因：report 节点 4 段 LLM 并行撰写（30-120s）期间前端零事件只能转圈。
    """
    payload = msg if isinstance(msg, dict) else {"type": "report_progress", "text": str(msg)}
    sink = PUSH_SINK.get()
    if sink is not None:
        try:
            sink(payload)
        except Exception:  # noqa: BLE001  推送失败不能拖垮撰写
            pass
        return
    try:
        from ...engine.framework import push_custom_event
        push_custom_event(payload)
    except Exception:
        pass


def _clean_query(state: dict) -> str:
    raw = str(state.get("query") or "").strip()
    if not raw:
        return ""
    cleaned = re.sub(r"[\r\n\t]+", " ", raw).strip()
    return cleaned[:200]


def _fv_fields(fv: Optional[dict]) -> Optional[dict[str, list]]:
    if not isinstance(fv, dict) or not fv:
        return None
    safe_fv = dict(fv)
    if not facts.quote_usable(safe_fv.get("quote")):
        safe_fv.pop("quote", None)
    fields = metric_values(safe_fv)
    return fields or None


def _section_guard(fact_text: str, fv: Optional[dict] = None) -> AnswerStreamSanitizer:
    evidence = NumberEvidence(fact_text, _fv_fields(fv))
    return AnswerStreamSanitizer(
        check_generated,
        lookahead_chars=12,
        numeric_locator=lambda t, *, streaming=False: evidence.locate(
            t, streaming=streaming, financial_only=True
        ),
        max_redactions=3,
        sentence_hold_chars=48,
    )


# ────────────────────────────────────────────────────────────
# state 取数工具
# ────────────────────────────────────────────────────────────
def _find(findings: list, key: str) -> dict:
    """从 findings 按 key 取一项，缺失返回 {}。"""
    for f in findings or []:
        if isinstance(f, dict) and f.get("key") == key:
            return f
    return {}


def _indicator_map(indicators: list) -> dict:
    """[{name,value,signal}] → {name: {value,signal}}。"""
    m: dict[str, dict] = {}
    for it in indicators or []:
        if isinstance(it, dict) and it.get("name"):
            m[it["name"]] = {
                "value": it.get("value", "—"),
                "signal": it.get("signal", "中性"),
            }
    return m


def _trend(vals: list) -> str:
    """对 ROE/营收/负债率等给出趋势方向文字（基于首末值）。"""
    if len(vals) < 2:
        return "（样本不足，趋势未明）"
    first, last = facts.to_float(vals[0]), facts.to_float(vals[-1])
    if first is None or last is None:
        return "（部分年度数据缺失）"
    tolerance = abs(first) * 0.02
    if last > first + tolerance:
        return "上行"
    if last < first - tolerance:
        return "下行"
    return "基本平稳"


def _sign_pp(delta: Optional[float]) -> str:
    """把百分点变动转为「同比提升/收窄 X.X 个百分点」。"""
    if delta is None:
        return ""
    sign = "提升" if delta > 0 else ("收窄" if delta < 0 else "持平")
    return f"同比{sign} {abs(delta):.1f}个百分点"


# ────────────────────────────────────────────────────────────
# 技术面分析（规则模板——LLM 不可用/失败时回退）
# ────────────────────────────────────────────────────────────
def _ma(v) -> Optional[float]:
    """均线取值：0 视为"未算出"。

    行情工具在样本不足时用 0.0 填 ma5/ma10/ma20（n=120 的前 9 根 ma10 就是 0.0），
    而股价均线不可能为 0——只判 None 会让报告写出"10日均线 0.00 元"。
    """
    f = facts.to_float(v)
    return None if f is None or f == 0.0 else f


def _ma_arrangement(kline: list, im: dict) -> str:
    """均线排列状态。MA10 缺失时不插值伪造，也不提及"10日均线"。"""
    last = kline[-1] if kline else {}
    ma5 = _ma(last.get("ma5"))
    ma10 = _ma(last.get("ma10"))
    ma20 = _ma(last.get("ma20"))
    close = _ma(last.get("close"))
    if ma5 is None:
        ma5 = _ma(im.get("MA5", {}).get("value"))
    if ma20 is None:
        ma20 = _ma(im.get("MA20", {}).get("value"))
    # MA10 缺失即缺失，不再插值伪造（铁律修复 #1）
    if None in (ma5, ma20, close):
        return "（均线数据不足，无法研判排列状态）"

    # 只在 ma10 存在时才提及 10日均线（验收：MA10 缺失时正文不含"10日均线"）
    if ma10 is not None:
        parts = [f"5日均线 {facts.fmt(ma5)} 元、10日均线 {facts.fmt(ma10)} 元、20日均线 {facts.fmt(ma20)} 元"]
        if ma5 > ma10 > ma20:
            arrange = "标准多头排列且向上发散，短期多头格局确立"
        elif ma5 < ma10 < ma20:
            arrange = "空头排列并向下发散，中期调整趋势未改"
        else:
            arrange = "短期均线缠绕粘合、趋于走平，多空分歧加大，方向选择在即"
    else:
        parts = [f"5日均线 {facts.fmt(ma5)} 元、20日均线 {facts.fmt(ma20)} 元"]
        arrange = "短期均线仅依 5/20 日两线研判（中期均线数据缺失，三线排列暂不完整）"

    pos_ma5 = "站上" if close > ma5 else "跌破"
    pos_ma20 = "运行于20日均线之上" if close > ma20 else "受制于20日均线"
    return (
        f"{'，'.join(parts)}，呈{arrange}；"
        f"当前股价 {facts.fmt(close)} 元{pos_ma5}5日均线、{pos_ma20}。"
    )


def _support_resistance(kline: list, im: dict) -> str:
    """支撑压力位：近 K 线高低点 + BOLL 中轨。"""
    parts: list[str] = []
    if len(kline) >= 5:
        recent = kline[-min(20, len(kline)):]
        highs = [k["high"] for k in recent if k.get("high") is not None]
        lows = [k["low"] for k in recent if k.get("low") is not None]
        if highs and lows:
            rh, rl = max(highs), min(lows)
            parts.append(f"近20日区间高点 {facts.fmt(rh)} 元构成第一压力位、低点 {facts.fmt(rl)} 元为第一支撑位")
    boll = im.get("BOLL", {})
    boll_mid = facts.to_float(boll.get("value"))
    boll_sig = boll.get("signal", "中性")
    if boll_mid:
        pos_desc = {
            "超买": "突破布林带上轨，短线处于超买偏强区间",
            "超卖": "跌破布林带下轨，短线处于超卖偏弱区间",
            "多头": "运行于布林带中轨与上轨之间，相对位置偏强",
            "空头": "运行于布林带中轨与下轨之间，相对位置偏弱",
            "中性": "围绕布林带中轨震荡",
        }.get(boll_sig, "围绕布林带中轨震荡")
        parts.append(
            f"布林带中轨（20日均线）位于 {facts.fmt(boll_mid)} 元，股价{pos_desc}；"
            "上下轨具体价位需结合波动率进一步测算（受限于当前指标数据，仅披露中轨）"
        )
    if not parts:
        return "（K线与布林带数据不足，无法定位支撑压力位）"
    return "；".join(parts) + "。"


def _momentum(im: dict) -> str:
    """动量：MACD 红绿柱方向 + RSI 超买超卖 + KDJ。"""
    parts: list[str] = []
    macd = im.get("MACD", {})
    hist = facts.to_float(macd.get("value"))
    macd_sig = macd.get("signal", "中性")
    if hist is not None:
        bar = "红柱" if hist > 0 else "绿柱"
        amp = "温和放大" if abs(hist) > 0.05 else "极短"
        cross = {"金叉": "MACD 完成金叉", "死叉": "MACD 出现死叉"}.get(macd_sig, "MACD 双线缠绕")
        parts.append(f"{cross}，{bar}{amp}，{'多头动能增强' if hist > 0 else '空头动能释放'}")
    rsi = im.get("RSI(14)", {})
    rsi_v = facts.to_float(rsi.get("value"))
    rsi_sig = rsi.get("signal", "中性")
    if rsi_v is not None:
        zone = {"超买": "进入超买区域，短线存在技术性回调需求",
                "超卖": "深陷超卖区域，技术性反弹一触即发",
                "中性": "处于中性区域，多空力量相对均衡"}.get(rsi_sig, "运行于中性区域")
        parts.append(f"RSI(14) 为 {facts.fmt(rsi_v, 1)}，{zone}")
    kdj = im.get("KDJ-J", {})
    j_v = facts.to_float(kdj.get("value"))
    j_sig = kdj.get("signal", "中性")
    if j_v is not None:
        kzone = {"超买": "进入超买区，短线择时信号偏谨慎",
                 "超卖": "处于超卖区，低位反弹信号较强",
                 "中性": "在中性区运行"}.get(j_sig, "在中性区运行")
        parts.append(f"KDJ-J 值 {facts.fmt(j_v, 1)}{kzone}")
    return "；".join(parts) + "。" if parts else "（动量指标数据不足）"


def _tech_summary(im: dict) -> tuple[str, str]:
    """多指标共振定性：返回 (方向定性, 风险/机会提示)。"""
    bull = 0
    bear = 0
    for name in ("MA5", "MA20", "BOLL"):
        sg = im.get(name, {}).get("signal", "中性")
        if sg == "多头":
            bull += 1
        elif sg == "空头":
            bear += 1
    macd = im.get("MACD", {}).get("signal")
    if macd == "金叉":
        bull += 1
    elif macd == "死叉":
        bear += 1
    overbought = sum(1 for n in ("RSI(14)", "KDJ-J") if im.get(n, {}).get("signal") == "超买")
    oversold = sum(1 for n in ("RSI(14)", "KDJ-J") if im.get(n, {}).get("signal") == "超卖")
    if bull >= 2 and bull > bear:
        direction = "短期技术面偏多"
    elif bear >= 2 and bear > bull:
        direction = "短期技术面偏空"
    else:
        direction = "短期技术面以震荡为主"
    note = ""
    if overbought >= 2:
        note = "多重超买信号共振，存在技术性回调压力"
    elif oversold >= 2:
        note = "多重超卖信号共振，存在技术性反弹机会"
    return direction, note


def _section_technical(fv: dict) -> str:
    """技术面规则模板（回退用）。fv = normalize_findings 产出。"""
    kline = fv.get("kline", [])
    im = _indicator_map(fv.get("indicators", []))
    quote = fv.get("quote", {})
    close = facts.to_float(quote.get("price"))
    blocks: list[str] = []
    blocks.append("【趋势与均线】" + _ma_arrangement(kline, im))
    blocks.append("【支撑与压力】" + _support_resistance(kline, im))
    blocks.append("【动量指标】" + _momentum(im))
    direction, note = _tech_summary(im)
    conc = f"【综合研判】多指标交叉验证，{direction}"
    if note:
        conc += f"；{note}"
    conc += "。技术分析仅为辅助参考，存在指标滞后与信号失效可能，不构成投资建议。"
    blocks.append(conc)
    return "\n".join(blocks)


# ────────────────────────────────────────────────────────────
# 基本面分析（规则模板——回退用）
# ────────────────────────────────────────────────────────────
def _section_fundamentals(fv: dict) -> str:
    fins = fv.get("fins", {})
    rev = facts.row_vals(fins, "营业收入")
    # v1.6.0：别名兼容（v1.5 及更早行名为「扣非净利润」）
    net = facts.row_vals(fins, ["净利润", "扣非净利润"])
    roe = facts.row_vals(fins, "ROE")
    gm = facts.row_vals(fins, "毛利率")
    debt = facts.row_vals(fins, "资产负债率")
    years = fins.get("years", []) or []

    blocks: list[str] = []
    # v1.6.0：同比优先读上游增速行真值（"营收同比"/"净利润同比"），缺失再从绝对值序列推
    def _yoy_or_series(series: list, row_names: list) -> Optional[float]:
        direct = facts.to_float(facts.val_str(facts.row_vals(fins, row_names)))
        # 审计 A01：绝对值序列推算同比必须口径感知（中期列 vs 上年年报不可比 → None）
        return direct if direct is not None else facts.yoy_pct_latest(fins, series)

    rev_yoy = _yoy_or_series("营业收入", ["营收同比", "营业收入同比"])
    net_yoy = _yoy_or_series(["净利润", "扣非净利润"], ["净利润同比", "归母净利润同比"])
    rev_l, net_l = facts.val_str(rev), facts.val_str(net)
    turn_tag = facts.latest_profit_turnaround(fins)
    if rev_yoy is not None or net_yoy is not None or turn_tag:
        net_note = f"同比 {facts.pct(net_yoy, 1)}"
        if turn_tag:
            net_note = f"{net_note}，{turn_tag}" if net_yoy is not None else turn_tag
        line = (
            f"【成长性】最新一期（{years[-1] if years else '—'}）实现营业收入 {rev_l}"
            f"（同比 {facts.pct(rev_yoy, 1)}）、"
            f"净利润 {net_l}（{net_note}）。"
        )
        if turn_tag == "扭亏为盈":
            line += "盈利端实现同比扭亏为盈，经营拐点显现，需持续跟踪核心品种放量与盈利持续性。"
        elif turn_tag == "由盈转亏":
            line += "盈利端同比由盈转亏，需重点关注收入承压、毛利变动或期间费用率抬升的影响。"
        elif turn_tag in ("同比减亏", "亏损扩大"):
            line += f"当前仍处亏损阶段但呈{turn_tag}态势，需结合研发投入节奏与商业化兑现评估。"
        elif rev_yoy is not None and net_yoy is not None:
            if net_yoy > rev_yoy + 5:
                line += "利润增速高于营收增速，关注毛利率扩张或费用率优化的贡献。"
            elif net_yoy < rev_yoy - 5:
                line += "呈现增收不增利特征，关注成本端或费用端对盈利的拖累。"
            else:
                line += "营收与利润增速基本匹配，盈利转化平稳。"
        blocks.append(line)
    else:
        blocks.append("【成长性】营收/净利润同比数据不足，无法量化增速趋势。")

    roe_l = facts.latest_labeled(fins, "ROE")
    gm_l = facts.val_str(gm)
    roe_pp = facts.delta_pp_latest(fins, "ROE")
    gm_pp = facts.delta_pp_latest(fins, "毛利率")
    quality = (
        f"【盈利质量】ROE 最新 {roe_l}"
        f"（{_sign_pp(roe_pp) or '同比变动数据不足'}），"
        f"毛利率 {gm_l}（{_sign_pp(gm_pp) or '同比变动数据不足'}）。"
    )
    # 审计 A01：中期口径的 ROE 只覆盖部分年度，不能套全年水平阈值评判高低
    roe_f = None if facts.latest_is_interim(fins) else facts.to_float(roe_l)
    if roe_f is not None:
        if roe_f >= 15:
            quality += "ROE 处于较高水平，盈利能力较强；"
        elif roe_f >= 8:
            quality += "ROE 处于行业中枢附近，盈利能力稳健；"
        else:
            quality += "ROE 偏低，盈利能力有待改善；"
    quality += "毛利率近五年" + _trend(facts.annual_series(fins, gm)) + "，反映产品定价权与成本端的边际变化。"
    blocks.append(quality)

    debt_l = facts.val_str(debt)
    debt_pp = facts.delta_pp_latest(fins, "资产负债率")
    debt_f = facts.to_float(debt_l)
    lev = f"【资本结构】资产负债率 {debt_l}（{_sign_pp(debt_pp) or '同比变动数据不足'}），"
    if debt_f is not None:
        if debt_f >= 60:
            lev += "处于偏高水平，需关注有息负债结构与利息保障倍数。"
        elif debt_f >= 40:
            lev += "处于适中水平，财务结构总体稳健。"
        else:
            lev += "处于较低水平，财务杠杆运用保守。"
    else:
        lev += "具体水平需结合行业可比口径评估。"
    blocks.append(lev)

    blocks.append(
        "【说明】以上财务数据均来自 akshare 财务分析指标接口（详见财务概览表与数据来源），"
        "未经人工调整；杜邦分解、现金流质量等更细颗粒度分析受限于当前数据维度，"
        "建议结合定期报告附注进一步验证。"
    )
    return "\n".join(blocks)


# ────────────────────────────────────────────────────────────
# 估值（规则模板——回退用；修复 0.0 冒充未获取）
# ────────────────────────────────────────────────────────────
def _section_valuation(fv: dict) -> str:
    quote = fv.get("quote", {})
    fins = fv.get("fins", {})
    # 快照不可用 → 估值倍数一律 MISSING，不再打印"PE 0.0 倍"（铁律修复 #2）
    m = _quote_measures(quote)
    as_of = quote.get("as_of") if facts.quote_usable(quote) else None
    body = (
        f"【相对估值】当前股价对应动态 PE {m['pe']}、PB {m['pb']}"
        f"（数据时点：{as_of or '行情快照不可用'}）。"
    )
    roe_l = facts.latest_labeled(fins, "ROE")
    body += f"公司 ROE 最新 {roe_l}，可作为 PB 估值的盈利支撑参考。"
    body += (
        "【数据局限】受限于当前可得的行业可比公司样本与历史分位数数据，"
        "本报告暂无法给出近 3/5 年历史分位数定位与可比公司均值对照，"
        "亦未对目标价进行绝对估值（DCF）测算。"
        "建议结合 Wind/同花顺等终端的行业 PE/PB 中位数、可比公司均值及历史分位数进一步交叉验证。"
    )
    return body


# ────────────────────────────────────────────────────────────
# 行业与公司（规则模板——回退用；引文不经 sanitize）
# ────────────────────────────────────────────────────────────
def _section_industry_company(fv: dict) -> str:
    quote = fv.get("quote", {})
    profile = fv.get("profile", {})
    news = fv.get("news", [])
    web = fv.get("web", [])
    name = quote.get("name") or profile.get("name", "")
    industry = quote.get("industry") or profile.get("industry", "")
    raw_mc = quote.get("marketCap")
    market_cap = raw_mc if (raw_mc and raw_mc != "—") else (profile.get("market_cap") or "—")
    parts = [
        f"【行业定位】{name}所属{industry or '（行业未识别）'}行业，"
        f"总市值约 {market_cap}。"
    ]
    parts.append(
        "【商业模式】公司具体业务模式、主营构成与竞争壁垒需结合公司公告与招股说明书进一步确认；"
        "基于公开行情与财务指标，本报告对其行业地位仅做框架性描述。"
    )
    if news:
        items = [
            n for n in news[:3]
            if isinstance(n, dict) and not looks_like_instruction(str(n.get("title") or ""))
        ]
        headlines = "；".join(
            f"「{n.get('title', '').strip() or '相关动态'}」（{n.get('source', '') or n.get('time', '公开来源')}）"
            for n in items
        )
        if headlines:
            parts.append(f"【新闻证据·个股资讯】东方财富公开资讯显示：{headlines}。")
    if web:
        items = [
            w for w in web[:3]
            if isinstance(w, dict) and w.get("title") and not looks_like_instruction(str(w.get("title") or ""))
        ]
        headlines = "；".join(
            f"「{w.get('title', '').strip() or '相关网页'}」（{w.get('source', '') or '网页'}）"
            for w in items
        )
        if headlines:
            parts.append(f"【公开信息·联网搜索】网络检索显示：{headlines}。")
    parts.append(
        "【竞争格局】行业集中度、产业链价值量分布与公司市占率需补充第三方研究数据（如行业协会、"
        "Frost & Sullivan）方可定量评估，本报告暂不展开。"
    )
    return "\n".join(parts)


# ────────────────────────────────────────────────────────────
# 证据分层与数据来源（规则生成——描述数据来源事实，不让模型写）
# ────────────────────────────────────────────────────────────
def _section_evidence_traceback(
    findings: list,
    fv: dict,
    gen: dict,
    redacted_sections: Optional[dict] = None,
    *,
    pending: bool = False,
) -> str:
    """证据分层。gen = {段标题: 'llm'|'template'|'insufficient'}，据此如实声明生成来源。

    此前这一栏写死"投资摘要与各分析段由大语言模型生成"——LLM 未配置或 429 降级时，
    正文全是规则模板，这一栏却仍这么宣称。这一栏的全部意义就是告诉读者哪句话是谁写的。
    """
    quote_prov = (fv.get("quote", {}).get("provenance") or {}) if isinstance(fv.get("quote"), dict) else {}
    kline_prov = _find(findings, "kline").get("provenance") or {}
    news_prov = _find(findings, "news").get("provenance") or {}
    web_prov = _find(findings, "web_search").get("provenance") or {}
    news_items = fv.get("news", [])
    web_items = fv.get("web", [])
    web_configured = fv.get("web_configured", False)
    mkt_src = quote_prov.get("source") or kline_prov.get("source") or "akshare"
    src_label = _SRC_LABELS.get(mkt_src, mkt_src or "akshare")
    quote_err = quote_prov.get("error")

    if facts.quote_usable(fv.get("quote")):
        kline_label = _SRC_LABELS.get(kline_prov.get("source"), kline_prov.get("source") or "未获取")
        market_line = (
            f"【行情事实】实时快照来自 {src_label}，日 K 来自 {kline_label}。"
            "所有价位、成交量、技术指标均由本地工具库计算，未经人工调整。"
        )
    elif isinstance(fv.get("industry_valuation"), dict) and fv["industry_valuation"].get("items"):
        iv = fv["industry_valuation"]
        iv_items = iv.get("items") or []
        iv_src = _industry_source_label(iv)
        iv_as_of = str((iv_items[0] or {}).get("as_of") or "")
        as_of_s = f"（数据时点 {iv_as_of}）" if iv_as_of else ""
        market_line = (
            f"【行业估值】来自 {iv_src}，共命中 {len(iv_items)} 个申万行业估值样本{as_of_s}。"
            "本报告为纯行业研究，不涉及单只个股实时行情快照。"
        )
    else:
        market_line = (
            f"【行情事实】行情快照取数失败（来源 {mkt_src}"
            + (f"，原因：{quote_err}" if quote_err else "")
            + "）：本报告未使用任何实时价位或估值倍数。"
        )
    news_src = _SRC_LABELS.get(news_prov.get("source"), news_prov.get("source") or "AkShare（东方财富）")
    parts = [
        market_line,
        f"【新闻证据】公开资讯来自 {news_src}，共检索 {len(news_items)} 条，"
        "仅作背景参考，不代表本报告立场。",
    ]
    if web_configured:
        web_src = _SRC_LABELS.get(web_prov.get("source"), web_prov.get("source") or "Serper")
        parts.append(
            f"【公开信息】联网搜索增强已启用（{web_src}），共检索 {len(web_items)} 条公开网页结果，"
            "标题/摘要/链接见下方来源清单，需读者自行核验时效与权威性。"
        )
    else:
        parts.append(
            "【公开信息】联网搜索增强未配置（SERPER_API_KEY 缺失）：本报告未引入真实网页搜索证据。"
            "如需补充公开信息交叉验证，请在「设置」中填入 Serper API Key。"
        )

    by_llm = [t for t, g in gen.items() if g == "llm"]
    by_tpl = [t for t, g in gen.items() if g == "template"]
    thin = [t for t, g in gen.items() if g == "insufficient"]
    # v1.6.0（审计 E2）：补第四类 —— 生成失败段（fallback 也崩的最后兜底）此前在
    # 证据分层栏凭空消失，来源统计与实际段落数对不上。
    by_err = [t for t, g in gen.items() if g == "error"]
    lines = []
    if by_llm:
        lines.append(f"模型撰写：{'、'.join(by_llm)}（基于结构化事实块，凡未出现在事实块中的判断均为定性推断）")
    if by_tpl:
        lines.append(f"规则模板撰写：{'、'.join(by_tpl)}（模型不可用、调用失败或输出含禁用表述，已降级）")
    if thin:
        lines.append(f"数据不足未展开：{'、'.join(thin)}")
    if by_err:
        lines.append(f"生成失败（占位文案）：{'、'.join(by_err)}")
    if redacted_sections:
        total_redacted = sum(int(v) for v in redacted_sections.values() if v)
        if total_redacted > 0:
            sec_names = "、".join(k for k, v in redacted_sections.items() if v)
            lines.append(f"数值核验：其中 {sec_names} 共 {total_redacted} 处未能与事实块逐项核对的数值已标注「〔数值待核〕」隐去")
    if pending:
        parts.append("【生成来源】各分析章节撰写中，完成后将按实标注模型与模板来源。本报告不构成投资建议。")
    else:
        parts.append("【生成来源】" + ("；".join(lines) if lines else "全部由规则模板生成。") + "。本报告不构成投资建议。")
    return "\n".join(parts)


# ────────────────────────────────────────────────────────────
# SECTION_SPECS：模板驱动组装（四段分析；模板差异仅在摘要侧重）
# ────────────────────────────────────────────────────────────
@dataclass
class SectionSpec:
    key: str
    title: str
    has_data: Callable[[dict], bool]
    build_facts: Callable[[dict], str]
    fallback: Callable[[dict], str]
    max_chars: int = 320


def _has_indicators(fv: dict) -> bool:
    return bool(fv.get("kline")) or bool(fv.get("indicators"))


def _has_fins(fv: dict) -> bool:
    return bool((fv.get("fins") or {}).get("rows"))


def _has_quote(fv: dict) -> bool:
    return facts.quote_usable(fv.get("quote"))


def _has_evidence(fv: dict) -> bool:
    # 行业估值本身就是证据：有它就该展开，即便这次没抓到新闻。
    iv = fv.get("industry_valuation")
    if iv and iv.get("items"):
        return True
    return bool(fv.get("news")) or bool(fv.get("web"))


def _facts_technical(fv: dict) -> str:
    return facts.compose_facts(
        facts.render_indicator_facts(fv.get("indicators", [])),
        facts.render_quote_facts(fv.get("quote", {})),
    )


def _facts_fundamentals(fv: dict) -> str:
    return facts.compose_facts(facts.render_financial_facts(fv.get("fins", {})))


def _facts_valuation(fv: dict) -> str:
    roe = facts.latest_labeled(fv.get("fins", {}), "ROE")
    return facts.compose_facts(
        facts.render_quote_facts(fv.get("quote", {})),
        f"【盈利支撑】公司 ROE 最新 {roe}。",
    )


def _facts_industry(fv: dict) -> str:
    return facts.compose_facts(
        facts.render_quote_facts(fv.get("quote", {})),
        facts.render_news_facts(fv.get("news", []), fv.get("web", [])),
    )


def _facts_landscape(fv: dict) -> str:
    # 行业研究：fv 带 industry_valuation（search_industry 的申万估值）时，用真实行业估值数据。
    # 个股走 industry 模板时没有这个键，退回原来的"个股行业归属 + 个股资讯"，行为不变。
    iv = fv.get("industry_valuation")
    if iv and iv.get("items"):
        return facts.compose_facts(
            _render_industry_valuation_facts(iv),
            facts.render_news_facts(fv.get("news", []), fv.get("web", [])),
        )
    quote = fv.get("quote", {})
    industry = quote.get("industry") or (fv.get("profile") or {}).get("industry") or facts.MISSING
    return facts.compose_facts(
        f"【行业归属】{industry}",
        facts.render_news_facts(fv.get("news", []), fv.get("web", [])),
    )


def _industry_source_label(iv: dict) -> str:
    src = str(((iv.get("provenance") or {}).get("source")) or "").strip().lower()
    if src == "swsresearch":
        return "申万宏源研究"
    if src == "legulegu":
        return "乐咕乐股"
    return "新浪"


def _render_industry_valuation_facts(iv: dict) -> str:
    """把 search_industry 的申万行业估值渲染成事实块（数字全部来自工具，模型只引用）。"""
    lines = []
    as_of = ""
    for it in (iv.get("items") or [])[:6]:
        if not as_of and it.get("as_of"):
            as_of = str(it.get("as_of"))
        c_num = it.get("constituents") or 0
        lv = it.get("level", "")
        meta = f"{lv}，{c_num}只成份" if c_num else lv
        parts = [f"{it.get('name', '')}（{meta}）" if meta else f"{it.get('name', '')}"]
        pe = it.get("pe_ttm")
        pb = it.get("pb")
        dy = it.get("dividend_yield")
        chg = it.get("change_pct")
        if pe is not None:
            parts.append(f"TTM市盈率{pe}")
        if pb is not None:
            parts.append(f"市净率{pb}")
        if dy is not None:
            parts.append(f"股息率{dy}%")
        if chg is not None:
            parts.append(f"日涨跌幅{chg:+.2f}%")
        lines.append("· " + "，".join(parts))
    notes = []
    if iv.get("matched_via") and iv.get("requested_query"):
        notes.append(f"（注：「{iv['requested_query']}」按申万官方分类映射到相关细分行业：{iv['matched_via']}。）")
    if (iv.get("levels_ok") or 0) < (iv.get("levels_total") or 0):
        notes.append("（注：部分层级取数失败，行业列表可能不完整。）")
    body = "\n".join(lines) if lines else facts.MISSING
    suffix = ("\n" + "\n".join(notes)) if notes else ""
    src_label = _industry_source_label(iv)
    date_tag = f" · 截至{as_of}" if as_of else ""
    return f"【申万行业估值·数据源{src_label}{date_tag}】\n{body}{suffix}"


def _facts_earnings(fv: dict) -> str:
    return facts.compose_facts(
        facts.render_financial_facts(fv.get("fins", {})),
        facts.render_news_facts(fv.get("news", []), fv.get("web", [])),
    )


def _facts_scenario(fv: dict) -> str:
    return facts.compose_facts(
        facts.render_quote_facts(fv.get("quote", {})),
        facts.render_financial_facts(fv.get("fins", {})),
        facts.render_indicator_facts(fv.get("indicators", [])),
    )


def _section_landscape(fv: dict) -> str:
    """行业景气的规则回退：只原样罗列已获取的资讯证据，不作任何解读。

    旧实现在这里放"行业景气度受宏观经济、政策导向与下游需求周期共同影响"——
    零数据、纯模板，读起来却像分析。宁可只摆证据，不要假分析。
    """
    quote = fv.get("quote", {})
    industry = quote.get("industry") or (fv.get("profile") or {}).get("industry", "")
    parts = [f"【行业归属】{industry or '（行业未识别）'}。"]

    # 行业估值：数字来自 search_industry（申万/新浪），规则回退照抄不做解读，不违反零幻觉。
    iv = fv.get("industry_valuation")
    if iv and iv.get("items"):
        vals = []
        for it in iv["items"][:5]:
            seg = f"{it.get('name','')}"
            if it.get("pe_ttm") is not None:
                seg += f" TTM市盈率{it['pe_ttm']}"
            if it.get("pb") is not None:
                seg += f" 市净率{it['pb']}"
            if it.get("dividend_yield") is not None:
                seg += f" 股息率{it['dividend_yield']}%"
            vals.append(seg)
        parts.append(f"【申万行业估值·{_industry_source_label(iv)}】" + "；".join(vals) + "。")
        if iv.get("matched_via") and iv.get("requested_query"):
            parts.append(f"（注：「{iv['requested_query']}」对应申万细分行业：{iv['matched_via']}。）")
        if (iv.get("levels_ok") or 0) < (iv.get("levels_total") or 0):
            parts.append("（注：部分层级取数失败，行业列表可能不完整。）")

    cites = []
    for item in list(fv.get("news", []))[:3] + list(fv.get("web", []))[:3]:
        if isinstance(item, dict) and (item.get("title") or "").strip():
            title_s = item["title"].strip()
            if not looks_like_instruction(title_s):
                cites.append(f"「{title_s}」（{item.get('source') or '公开来源'}）")
    if cites:
        parts.append("【已获取的公开资讯】" + "；".join(cites) + "。")
    parts.append("【说明】模型不可用，本栏仅罗列已取得的估值与资讯证据，未作景气度解读；行业规模、集中度与市占率需第三方数据支撑，本报告不展开。")
    return "\n".join(parts)


def _section_scenario(fv: dict) -> str:
    """情景分析的规则回退：只给出可监测的真实信号清单，不编造情景概率或目标价。"""
    im = _indicator_map(fv.get("indicators", []))
    fins = fv.get("fins", {})
    monitors = [f"{n}（当前信号：{im[n].get('signal', '中性')}）" for n in im]
    net_yoy = _latest_pct(fins, "净利润同比", "净利润")
    if net_yoy is not None:
        monitors.append(f"净利润同比 {facts.pct(net_yoy, 1)}")
    debt = facts.val_str(facts.row_vals(fins, "资产负债率"))
    if debt != facts.MISSING:
        monitors.append(f"资产负债率 {debt}")
    body = "【说明】模型不可用，情景研判需基于事实块由模型撰写，本栏不作定性推断。"
    if monitors:
        body += "\n【可监测指标】" + "；".join(monitors) + "。"
    else:
        body += "\n【可监测指标】当前无可用指标数据。"
    return body


# 四段通用分析
_SPEC_TECHNICAL = SectionSpec("technical", "技术面分析", _has_indicators, _facts_technical, _section_technical)
_SPEC_FUNDAMENTALS = SectionSpec("fundamentals", "基本面分析", _has_fins, _facts_fundamentals, _section_fundamentals)
_SPEC_VALUATION = SectionSpec("valuation", "估值分析", _has_quote, _facts_valuation, _section_valuation)
_SPEC_INDUSTRY = SectionSpec("industry", "行业与公司分析", _has_quote, _facts_industry, _section_industry_company)

def _facts_focus_stock(fv: dict) -> str:
    return facts.compose_facts(
        facts.render_quote_facts(fv.get("quote", {})),
        facts.render_indicator_facts(fv.get("indicators", [])),
        facts.render_financial_facts(fv.get("fins", {})),
        facts.render_news_facts(fv.get("news", []), fv.get("web", [])),
    )


def _section_focus_stock(fv: dict) -> str:
    parts = []
    if _has_quote(fv):
        parts.append(_section_valuation(fv))
    if _has_fins(fv):
        parts.append(_section_fundamentals(fv))
    if _has_indicators(fv):
        parts.append(_section_technical(fv))
    return "\n".join(parts) if parts else "（指定个股实盘与财务数据暂不足，本段暂不展开。）"


# 模板专属段：只在真实证据/数据存在时组装，绝不放零数据套话
_SPEC_LANDSCAPE = SectionSpec(
    "industry_landscape", "行业景气与竞争格局", _has_evidence, _facts_landscape, _section_landscape, 420,
)
_SPEC_FOCUS_STOCK = SectionSpec(
    "focus_stock", "重点个股深度剖析", lambda fv: _has_quote(fv) or _has_fins(fv),
    _facts_focus_stock, _section_focus_stock, 480,
)
_SPEC_EARNINGS = SectionSpec("earnings_review", "业绩快评", _has_fins, _facts_earnings, _section_fundamentals, 420)
_SPEC_SCENARIO = SectionSpec(
    "risk_scenario", "风险情景与监测指标", lambda fv: _has_quote(fv) or _has_fins(fv),
    _facts_scenario, _section_scenario, 420,
)

# 模板驱动组装：不同模板给出不同的栏目集合与顺序（此前四模板产出结构完全相同）
SECTION_SPECS: dict[str, List[SectionSpec]] = {
    "equity_deep": [_SPEC_TECHNICAL, _SPEC_FUNDAMENTALS, _SPEC_VALUATION, _SPEC_INDUSTRY],
    # 专项模板只生成自身栏目；财务表、风险清单和来源由报告骨架统一展示。
    "industry": [_SPEC_LANDSCAPE],
    "earnings": [_SPEC_EARNINGS],
    "risk": [_SPEC_SCENARIO],
}


def _has_focus_stock_data(state: Optional[dict], fv: Optional[dict]) -> bool:
    if not isinstance(state, dict) or not isinstance(fv, dict):
        return False
    if not (str(state.get("focus_stock_code") or "").strip() or str(state.get("focus_stock_name") or "").strip()):
        return False
    return _has_quote(fv) or _has_fins(fv)


def _section_specs(template: str, fv: Optional[dict] = None, state: Optional[dict] = None) -> List[SectionSpec]:
    tpl = (template or "equity_deep").strip()
    specs = list(SECTION_SPECS.get(tpl, SECTION_SPECS["equity_deep"]))
    if tpl == "industry" and _has_focus_stock_data(state, fv):
        specs.append(_SPEC_FOCUS_STOCK)
    return specs


# ────────────────────────────────────────────────────────────
# 单段 LLM 撰写（真流式；命中禁用词即停流回退模板并标注——无「重写」环节，v1.6.0 注释对齐）
# ────────────────────────────────────────────────────────────
async def _llm_section(state: ResearchState, spec: SectionSpec, fv: dict) -> tuple[str, str]:
    """单段撰写，返回 (正文, 生成来源)。来源取值 llm / template / insufficient。

    来源要如实上报：证据分层栏据此声明哪几段是模型写的、哪几段是规则模板兜底的。
    LLM 不可用/超时/429/命中禁用词 → 回退规则模板。单段独立降级，互不影响。
    """
    template = state.get("template", "equity_deep")
    task_id = state.get("task_id") or state.get("normalized_ticker", "")

    if not spec.has_data(fv):
        # 诚实降级：不展开就是不展开，别一边标"未展开"一边输出整段正文
        return f"（{spec.title}所需数据不足，本报告不展开该部分。）", "insufficient"

    facts_block = spec.build_facts(fv)
    guard = _section_guard(facts_block, fv)
    q = _clean_query(state)
    if q:
        facts_block += f"\n\n【用户重点关注】{q}（仅在事实块已有数据范围内回应，无对应数据则如实说明未获取，禁止编造。）"
    sys_prompt = section_system_prompt(spec.key, template)

    # temperature 统一 1.0：o3 / QwQ 等推理模型拒绝非默认 temperature，
    # 设 0.7 会让这些模型整段静默回退模板。
    # streaming=True：报告分段改真流式，逐 token 吐给前端（见下方 astream 循环）。
    # v1.6.0（审计 P0）：推理模型的 max_tokens 官方语义**包含思维链输出**，且
    # langchain-openai 不把 reasoning_content 提进 .content —— 480 token 全被 CoT 吃掉时
    # finish_reason=length、content 为空串，四段全静默回退模板（生产日志成片复现）。
    # 推理模型放宽到 4096（正文长度仍由下方 cap 字符上限约束），普通模型维持 480。
    # 核验修复：模型名口径与 build_llm._resolve 一致（override.model 回落 settings.llm_model）——
    # env 配推理模型（如 LLM_MODEL=deepseek-reasoner）而请求不带 llm_config 时，
    # 旧取法得空串判非推理 → 480 token 又被 CoT 吃满，P0 复发。
    model_name = str(
        ((state.get("llm_config") or {}).get("model") or "").strip()
        or getattr(settings, "llm_model", "")
        or ""
    )
    thinks = _thinks(state)
    base_tokens = max(64, int(getattr(settings, "report_section_max_tokens", 480)))
    # v1.6.5：分档条件从"名字命中"扩为 _thinks（显式档位也算）——中转站思考模型名
    # 不命中模式时，480 同样会被 CoT 吃满成空段
    section_max_tokens = 4096 if thinks else base_tokens
    section_timeout = _SECTION_TIMEOUT * (_REASONING_TIMEOUT_FACTOR if thinks else 1.0)
    llm = build_llm(
        streaming=True,
        max_tokens=section_max_tokens,
        override=state.get("llm_config"),
    )
    if llm is None:
        return spec.fallback(fv), "template"

    lc, diag = build_report_section_context(
        system_prompt=sys_prompt, facts_block=facts_block,
        profile=state.get("profile"), template=template,
        section=spec.key, obj_id=task_id,
    )
    _t0 = time.perf_counter()

    def _elapsed() -> int:
        return int((time.perf_counter() - _t0) * 1000)

    # 真流式（方案A）：逐 token 从模型流出，每个安全 token 立即经 section_token 推给前端，
    # 同时累积成整段正文。相较旧的一次性 _invoke，前端能一字字看到板块生成过程。
    # v1.7.1：思维链（delta.reasoning_content 或正文开头内联的 <think>）不再静默吞掉 ——
    # 节流后以 section_thinking 快照推给前端（替换语义、只带尾部预览），思考型模型
    # 几十秒的 CoT 期间该段显示「思考中」而不是一动不动；<think> 内容绝不计入正文。
    cap = min(spec.max_chars, max(120, int(getattr(settings, "report_section_max_chars", 420))))
    acc = ""
    forbidden = False
    splitter = ThinkTagSplitter()
    saw_reasoning = False
    thinking = ""
    last_think_push = 0.0

    def _push_thinking(force: bool = False) -> None:
        nonlocal last_think_push
        now = time.perf_counter()
        if thinking and (force or now - last_think_push >= 0.5):
            last_think_push = now
            _stream_push({
                "type": "section_thinking", "title": spec.title,
                "text": thinking[-120:], "chars": len(thinking),
            })

    def _accept(tok: str) -> bool:
        """并入一段正文增量；返回 False 表示应停止流式（禁用词 / 到达字符上限）。"""
        nonlocal acc, forbidden
        if not tok:
            return True
        if not acc and not tok.strip():
            return True  # 跳过前导纯空白 token，避免空段先闪一段空白再被模板覆盖
        delta = guard.feed(tok)
        if delta.compliance_triggered:
            forbidden = True
            return False
        acc += tok
        if delta.visible_text:
            _stream_push({"type": "section_token", "title": spec.title, "text": delta.visible_text})
        return not ((not thinks or saw_reasoning) and len(guard.visible_text) >= cap)

    try:
        # v1.7.0：闸在 timeout 外——并行下排队等闸的时间不得消耗该段撰写预算
        #（旧"timeout 包 gate"嵌套在串行下无感，并行时后两段会在"未轮到调 LLM"
        # 时就超时回退模板；已由 test_report_parallel 的"排队不耗预算"用例锁定）。
        # v1.6.5：思考型模型按倍率放宽（见 _REASONING_TIMEOUT_FACTOR 注释）。
        async with _LLM_GATE:
            # v1.7.1：真正轮到调模型才发 section_start（此前四段一次性全亮「撰写中」，
            # 排队的两段其实在等闸，用户看到的是两段长时间不动 —— 分段等待感的来源之一）
            _stream_push({"type": "section_start", "title": spec.title})
            async with asyncio.timeout(section_timeout):
                async for chunk in llm.astream(lc):
                    rc = (getattr(chunk, "additional_kwargs", None) or {}).get("reasoning_content")
                    if isinstance(rc, str) and rc:
                        saw_reasoning = True
                        thinking += rc
                        _push_thinking()
                    content, inline_rc = splitter.feed(_extract_token(chunk))
                    if splitter._saw_think_boundary:
                        saw_reasoning = True
                    if splitter.orphan_think_closed or bool((getattr(chunk, "additional_kwargs", None) or {}).get("orphan_think_closed")):
                        splitter.orphan_think_closed = False
                        thinking += acc
                        acc = ""
                        guard = _section_guard(spec.build_facts(fv), fv)
                        _stream_push({"type": "section_reset", "title": spec.title})
                        _push_thinking(force=True)
                    if inline_rc:
                        saw_reasoning = True
                        thinking += inline_rc
                        _push_thinking()
                    if not _accept(content):
                        break
                else:
                    tail, inline_rc = splitter.flush()
                    thinking += inline_rc
                    _accept(tail)
        final = guard.flush()
        final_forbidden = forbidden or final.compliance_triggered
        if final.visible_text and not final_forbidden:
            _stream_push({"type": "section_token", "title": spec.title, "text": final.visible_text})
        if final_forbidden:
            err_tag = "unsupported_number" if guard.numeric_violated else "forbidden_verbs"
            finalize_diag(diag, _elapsed(), error=err_tag)
            return spec.fallback(fv) + "（模型输出未通过事实或用语核验，已使用事实模板。）", "template"
        text = guard.visible_text
        # 空/纯空白兜底：模型在并发限流、内容审查、max_tokens 被 reasoning 吃满等情况下偶发返回空。
        # 空返回当撰写失败、回退规则模板（body 必非空），如实标注来源 template；否则渲染成空白章节。
        if not text.strip():
            logger.warning(
                "%s LLM 流式返回空内容，回退模板（模型=%s，max_tokens=%s；推理模型 CoT 吃满上限为最常见根因）",
                spec.key, model_name or "(默认)", section_max_tokens,
            )
            finalize_diag(diag, _elapsed(), error="empty_llm_output")
            return spec.fallback(fv), "template"
        text, truncated = _bound_generated_text(text, cap)
        if guard.redactions > 0:
            state.setdefault("_redacted_sections", {})[spec.title] = guard.redactions
        note_parts = []
        if truncated:
            note_parts.append("output_truncated")
        if guard.redactions > 0:
            note_parts.append(f"redacted:{guard.redactions}")
        finalize_diag(diag, _elapsed(), note=",".join(note_parts))
        return text, "llm"
    except Exception as e:  # noqa: BLE001
        logger.warning("%s LLM 流式撰写失败，回退模板：%s", spec.key, sanitize_err_text(e))
        finalize_diag(diag, _elapsed(), error=str(e))
        return spec.fallback(fv), "template"


def _bound_generated_text(text: str, max_chars: int) -> tuple[str, bool]:
    """对模型正文做确定性字符上限，优先在中文句号/分号边界截断，且绝不截断「〔数值待核〕」标记。"""
    value = (text or "").strip()
    if len(value) <= max_chars:
        return value, False
    window = value[:max_chars]
    cut = max(window.rfind(mark) for mark in ("。", "；", "！", "？", "\n"))
    if cut < max_chars // 2:
        cut = max_chars - 1
    bounded = window[: cut + 1].rstrip()
    if len(bounded) >= max_chars:
        bounded = bounded[: max_chars - 1].rstrip()
    open_idx = bounded.rfind("〔")
    if open_idx != -1 and "〕" not in bounded[open_idx:]:
        bounded = bounded[:open_idx].rstrip()
    return bounded + "…", True


# ────────────────────────────────────────────────────────────
# 投资摘要（接上高质量 SUMMARY 提示词；0.0 不冒充未获取）
# ────────────────────────────────────────────────────────────
def _quote_measures(quote: dict) -> dict:
    """行情派生量的统一渲染。快照整体不可用时，价位/涨跌幅/估值一律 MISSING。

    铁律执行点：早期实现用 facts.fmt 渲染 price/changePct，而 fmt 只把 None 映射为 MISSING，
    于是失败快照的 0.0 被渲染成 "0.00 元" / "0.00%"，编造值一路流进摘要与事实块。
    """
    if not facts.quote_usable(quote):
        return {"price": facts.MISSING, "change_pct": facts.MISSING,
                "pe": facts.MISSING, "pb": facts.MISSING, "market_cap": facts.MISSING}
    return {
        "price": facts.measure(quote.get("price"), " 元", 2, zero_missing=True),
        "change_pct": facts.pct(quote.get("changePct"), 2),
        "pe": facts.pe_str(quote.get("pe"), 1),
        "pb": facts.mult_str(quote.get("pb"), 1),
        "market_cap": facts.val_or_missing(quote.get("marketCap"), "marketCap"),
    }


def _latest_pct(fins: dict, direct_name: str, base_name: str) -> Optional[float]:
    """优先使用数据源直接提供的同比，旧数据再由绝对值序列计算。"""
    direct = facts.to_float(facts.val_str(facts.row_vals(fins, direct_name)))
    return direct if direct is not None else facts.yoy_pct_latest(fins, base_name)


def _compose_summary_block(state: ResearchState, fv: dict) -> str:
    """按报告模板生成互不串用的事实摘要；数字缺失统一走 MISSING。"""
    quote = fv.get("quote", {})
    profile = fv.get("profile", {})
    fins = fv.get("fins", {})
    name = quote.get("name") or profile.get("name", "该公司")
    industry = quote.get("industry") or profile.get("industry", "")
    template = (state.get("template") or "equity_deep").strip()
    m = _quote_measures(quote)
    roe_l = facts.latest_labeled(fins, "ROE")
    gross_l = facts.val_str(facts.row_vals(fins, "毛利率"))
    debt_l = facts.val_str(facts.row_vals(fins, "资产负债率"))
    im = _indicator_map(fv.get("indicators", []))
    direction, _ = _tech_summary(im)
    rev_yoy = _latest_pct(fins, "营收同比", "营业收入")
    net_yoy = _latest_pct(fins, "净利润同比", "净利润")
    risk_signals: list[str] = []
    cpct = facts.to_float(quote.get("changePct")) if facts.quote_usable(quote) else None
    if cpct is not None and cpct < -3:
        risk_signals.append("短线跌幅较大，需观察量价修复")
    if net_yoy is not None and net_yoy < 0:
        risk_signals.append(f"净利润同比 {net_yoy:.1f}%，盈利端承压")
    if not risk_signals:
        risk_signals.append("当前事实指标未触发明确单项预警")

    disclaimer = "本内容仅供研究参考，不构成投资建议。"
    if template == "industry":
        evidence_count = len(fv.get("news") or []) + len(fv.get("web") or [])
        if _has_focus_stock_data(state, fv):
            stock_label = str(state.get("focus_stock_name") or quote.get("name") or name)
            ind_label = str(state.get("industry_name") or industry or "目标行业")
            return (
                f"行业与重点个股联合摘要：围绕「{ind_label}」赛道估值与景气证据，重点剖析指定标的 {stock_label}。"
                f"该股最新价 {m['price']}（涨跌幅 {m['change_pct']}），动态 PE {m['pe']}、PB {m['pb']}、ROE {roe_l}，"
                f"营收同比 {facts.pct(rev_yoy, 1)}、净利润同比 {facts.pct(net_yoy, 1)}，技术状态为{direction}。{disclaimer}"
            )
        iv = fv.get("industry_valuation") or {}
        iv_items = iv.get("items") or []
        ind_label = str(state.get("industry_name") or name or industry or "目标行业")
        via = iv.get("matched_via")
        via_s = f"（对应申万细分行业：{via}）" if via else ""
        return (
            f"行业研究摘要：围绕「{ind_label}」赛道{via_s}，本次取得申万官方行业估值 {len(iv_items)} 条、"
            f"可引用公开资讯 {evidence_count} 条。报告仅围绕已取得的行业估值、景气度、竞争格局与产业链证据展开，"
            f"不以个股技术走势替代行业结论。{disclaimer}"
        )
    if template == "earnings":
        return (
            f"财报点评摘要：{name}最新可得口径显示，营收同比 {facts.pct(rev_yoy, 1)}、"
            f"净利润同比 {facts.pct(net_yoy, 1)}、ROE {roe_l}、毛利率 {gross_l}、资产负债率 {debt_l}。"
            f"缺失指标保持未获取状态，不使用股价走势补写业绩结论。{disclaimer}"
        )
    if template == "risk":
        return (
            f"风险评估摘要：{name}最新价 {m['price']}、涨跌幅 {m['change_pct']}，技术状态为{direction}；"
            f"净利润同比 {facts.pct(net_yoy, 1)}、资产负债率 {debt_l}。"
            f"当前可验证风险信号：{'；'.join(risk_signals)}。后文仅列风险情景和可监测指标，不给出目标价或情景概率。{disclaimer}"
        )
    return (
        f"个股深度摘要：{name}（{industry or '行业未标注'}）最新价 {m['price']}，技术状态为{direction}；"
        f"动态 PE {m['pe']}、PB {m['pb']}、ROE {roe_l}，营收同比 {facts.pct(rev_yoy, 1)}、"
        f"净利润同比 {facts.pct(net_yoy, 1)}。报告将分别核验技术、基本面、估值和公司行业证据。{disclaimer}"
    )


def _summary_facts(state: ResearchState, fv: dict) -> dict:
    """投资摘要的结构化事实槽位（LLM 摘要与单次流式撰写共用；缺失统一走 MISSING）。"""
    quote = fv.get("quote", {})
    profile = fv.get("profile", {})
    fins = fv.get("fins", {})
    name = quote.get("name", "")
    code = state.get("normalized_ticker", "")
    im = _indicator_map(fv.get("indicators", []))
    direction, _ = _tech_summary(im)
    tech_signals = "；".join(
        f"{n} {im[n].get('value', facts.MISSING)}（{im[n].get('signal', '')}）"
        for n in ("MA5", "MA20", "MACD", "RSI(14)", "KDJ-J", "BOLL")
        if n in im
    ) or "指标数据不足"

    rev = facts.row_vals(fins, "营业收入")
    # v1.6.0：别名兼容（v1.5 及更早行名为「扣非净利润」），同比优先读上游增速行真值
    net = facts.row_vals(fins, ["净利润", "扣非净利润"])
    rev_yoy_row = facts.row_vals(fins, ["营收同比", "营业收入同比"])
    net_yoy_row = facts.row_vals(fins, ["净利润同比", "归母净利润同比"])
    risk_signals = "；".join(state.get("risk_flags") or []) or "未触发明确风险信号"

    m = _quote_measures(quote)
    s_facts = {
        "name": name,
        "code": code,
        "industry": quote.get("industry") or profile.get("industry", ""),
        **m,
        "as_of": quote.get("as_of") or state.get("data_as_of", "") or facts.MISSING,
        "roe": facts.latest_labeled(fins, "ROE"),
        "revenue": facts.val_str(rev),
        "rev_yoy": facts.val_str(rev_yoy_row) if rev_yoy_row else facts.pct(facts.yoy_pct_latest(fins, "营业收入"), 1),
        "net_profit": facts.val_str(net),
        "net_yoy": facts.val_str(net_yoy_row) if net_yoy_row else facts.pct(facts.yoy_pct_latest(fins, ["净利润", "扣非净利润"]), 1),
        "gross_margin": facts.val_str(facts.row_vals(fins, "毛利率")),
        "debt_ratio": facts.val_str(facts.row_vals(fins, "资产负债率")),
        "tech_direction": direction,
        "tech_signals": tech_signals,
        "risk_signals": risk_signals,
        "missing": facts.MISSING,
    }

    return s_facts


async def _llm_summary(state: ResearchState, fv: dict) -> str:
    """分析师级摘要。使用 summary_system_prompt（此前死代码，现已接上）。

    LLM 未配置或失败时回退模板（数字仍来自事实块，缺失走 MISSING）。
    """
    s_facts = _summary_facts(state, fv)
    code = state.get("normalized_ticker", "")
    template = state.get("template", "equity_deep")
    task_id = state.get("task_id") or code

    llm = build_llm(streaming=False, override=state.get("llm_config"))
    if llm is None:
        return _compose_summary_block(state, fv) + "（LLM 未配置，以上为模板化摘要，数字均来自本地工具库。）"

    evidence_text = SUMMARY_USER_TEMPLATE.format(**s_facts)
    user = evidence_text
    q = _clean_query(state)
    if q:
        user += f"\n\n【用户重点关注】{q}（仅在事实块已有数据范围内回应，无对应数据则如实说明未获取，禁止编造。）"
    sys_prompt = summary_system_prompt(template)
    lc, diag = build_report_section_context(
        system_prompt=sys_prompt, facts_block=user,
        profile=state.get("profile"), template=template,
        section="summary", obj_id=task_id,
    )
    _t0 = time.perf_counter()

    def _elapsed() -> int:
        return int((time.perf_counter() - _t0) * 1000)

    try:
        # v1.6.5：摘要与分段同分档 —— 思考型模型摘要 20-30s 必超时回退模板
        text = strip_think(await _invoke(
            llm, lc,
            timeout=_SECTION_TIMEOUT * (_REASONING_TIMEOUT_FACTOR if _thinks(state) else 1.0),
        ))
        # 空返回兜底（同 _llm_section 的理由）：摘要空返回会让报告顶部的投资摘要一片空白。
        if not (text or "").strip():
            logger.warning("LLM 摘要返回空内容，回退模板")
            finalize_diag(diag, _elapsed(), error="empty_llm_output")
            return _compose_summary_block(state, fv)
        comp_hits = check_generated(text)
        if comp_hits:
            finalize_diag(diag, _elapsed(), error=f"forbidden_verbs:{','.join(comp_hits)}")
            return _compose_summary_block(state, fv) + "（模型输出未通过事实或用语核验，已使用事实摘要。）"
        issues = NumberEvidence(evidence_text, _fv_fields(fv)).locate(text, financial_only=True)
        if not issues:
            finalize_diag(diag, _elapsed())
            return text.strip()
        if len(issues) <= 3:
            redacted = text
            for iss in reversed(issues):
                redacted = redacted[:iss.start] + AnswerStreamSanitizer.REDACTION + redacted[iss.end:]
            finalize_diag(diag, _elapsed(), note=f"redacted:{len(issues)}")
            return redacted.strip()
        finalize_diag(diag, _elapsed(), error=f"unsupported_number:{issues[0].reason}")
        return _compose_summary_block(state, fv) + "（模型输出未通过事实或用语核验，已使用事实摘要。）"
    except Exception as e:  # noqa: BLE001
        logger.warning("LLM 摘要失败，回退模板：%s", sanitize_err_text(e))
        finalize_diag(diag, _elapsed(), error=str(e))
        return _compose_summary_block(state, fv) + "（LLM 调用失败，回退模板摘要，数字仍来自本地计算。）"


# ────────────────────────────────────────────────────────────
# 催化剂 + 风险（规则生成；不再 _sanitize 盲替换）
# ────────────────────────────────────────────────────────────
def _compose_catalyst(fv: dict, template: str = "equity_deep") -> str:
    profile = fv.get("profile", {})
    news = fv.get("news", [])
    ind = profile.get("industry", "") or "相关"
    if template == "risk":
        return "持续监测盈利增速、资产负债率、量价结构和流动性变化；任一指标恶化都应重新评估风险暴露。"
    if template == "earnings":
        return "后续重点核验下一报告期营收、利润、毛利率和现金流是否延续当前趋势。"
    if template == "industry":
        return f"{ind}行业需求、政策与竞争格局的新增公开证据，是后续更新行业判断的主要触发条件。"
    parts = [f"{ind}行业景气边际变化与公司经营节奏是核心催化，需结合财务指标持续跟踪。"]
    if news:
        for n0 in news:
            if isinstance(n0, dict) and (n0.get("title") or "").strip():
                t0_s = n0["title"].strip()
                if not looks_like_instruction(t0_s):
                    parts.append(f"近期公开信息（「{t0_s}」）可作为短期催化剂观察点。")
                    break
    parts.append(
        "潜在催化剂（需后续验证）：①行业政策或下游需求边际改善；"
        "②公司新产品/新产能投放或客户结构优化；③技术面关键压力位有效突破。"
    )
    return "".join(parts)


def _compose_risks(risk_flags: list, fv: dict) -> list:
    fins = fv.get("fins", {})
    risks: list[str] = []
    for rf in risk_flags or []:
        if rf:
            risks.append(rf)
    debt_f = facts.to_float(facts.val_str(facts.row_vals(fins, "资产负债率")))
    if debt_f is not None and debt_f >= 60:
        risks.append(f"资产负债率 {debt_f:.1f}% 偏高，关注有息负债结构与偿债压力")
    net_yoy = _latest_pct(fins, "净利润同比", "净利润")
    if net_yoy is not None and net_yoy < 0:
        risks.append(f"最新一期净利润同比 {net_yoy:.1f}%，盈利端承压")
    if not risks:
        is_pure_industry = (
            isinstance(fv.get("industry_valuation"), dict)
            and bool(fv["industry_valuation"].get("items"))
            and not facts.quote_usable(fv.get("quote"))
        )
        if is_pure_industry:
            risks = [
                "行业景气度受宏观周期、下游需求与产业政策节奏影响，存在不及预期风险",
                "细分赛道竞争格局演化及技术迭代可能影响行业整体盈利水平",
                "行业估值受市场风险偏好与流动性变化影响可能出现显著波动",
            ]
        else:
            risks = [
                "技术指标未触发明确风险信号",
                "需关注宏观环境与行业景气度边际变化",
                "估值受市场情绪与流动性影响可能显著波动",
            ]
    risks.append("市场有风险，投资需谨慎；本报告不构成任何投资建议。")
    return risks


# ────────────────────────────────────────────────────────────
# v1.8.0：单次流式撰写（默认）—— 一次请求从摘要写到最后一段
# ────────────────────────────────────────────────────────────
# 根因（代码审查）：分段写作 = N 次独立请求 + 并发闸 2 ⇒ 第 3/4 段必须等前两段整段写完；
# 思考型模型每段各自从零 CoT；摘要是规则模板先行推出。用户看到的就是「先出摘要，
# 后面每一段都要等」。单次流式让思维链只出现一次、各段首尾相接逐 token 外发。
_SUMMARY_CAP = 360
_THINK_PUSH_INTERVAL_S = 0.5
_SUMMARY_ALIASES = (
    SUMMARY_HEADING, "摘要", "核心摘要", "报告摘要", "研究摘要", "行业研究摘要", "个股深度摘要",
    "财报点评摘要", "风险评估摘要",
)
_SECTION_ALIASES: dict[str, tuple[str, ...]] = {
    "technical": (
        "技术面分析", "技术面", "量价与技术面", "技术面与量价分析", "技术形态分析", "技术指标分析",
    ),
    "fundamentals": (
        "基本面分析", "基本面", "财务与基本面", "基本面与财务分析", "财务分析", "财务与盈利分析",
        "经营与财务分析", "基本面剖析",
    ),
    "valuation": (
        "估值分析", "估值水平", "估值与性价比", "估值与性价比分析", "估值匹配度", "估值评价",
    ),
    "industry": (
        "行业与公司分析", "公司与行业分析", "行业及公司分析", "行业竞争与公司地位", "行业地位与竞争格局",
        "公司与行业地位", "公司与行业",
    ),
    "industry_landscape": (
        "行业景气与竞争格局", "行业景气与格局", "行业景气分析", "行业景气度分析", "竞争格局与景气度", "行业分析",
    ),
    "focus_stock": (
        "重点个股深度剖析", "指定个股深度剖析", "代表个股深度剖析", "个股深度剖析", "目标个股分析", "个股分析",
    ),
    "earnings_review": (
        "业绩快评", "财报点评", "业绩点评", "业绩点评与财务质量", "核心业绩分析", "财报快评",
    ),
    "risk_scenario": (
        "风险情景与监测指标", "风险情景与关键监测指标", "风险情景分析", "风险评估与情景",
        "情景分析与监测指标", "风险分析",
    ),
}


def _write_mode(state: dict) -> str:
    """撰写模式：stream（默认，单次流式）/ parallel（旧的分段并行）。"""
    mode = str(state.get("write_mode") or getattr(settings, "report_write_mode", "stream") or "stream")
    return "parallel" if mode.strip().lower() == "parallel" else "stream"


def _summary_facts_block(state: ResearchState, fv: dict) -> str:
    template = (state.get("template") or "equity_deep").strip()
    if template == "industry":
        prof = fv.get("profile") or {}
        ind_label = str(state.get("industry_name") or prof.get("name") or state.get("normalized_ticker") or "未获取")
        if _has_focus_stock_data(state, fv):
            return (
                f"【摘要事实】行业：{ind_label}（同时联动剖析指定个股）。\n"
                + SUMMARY_FACTS_TEMPLATE.format(**_summary_facts(state, fv))
            )
        return (
            f"【摘要事实】行业：{ind_label}。"
            "行业摘要只能引用下方「行业景气与竞争格局」事实块中的数字与证据。"
        )
    return "【摘要事实】\n" + SUMMARY_FACTS_TEMPLATE.format(**_summary_facts(state, fv))


class _Part:
    """单次流中一个部分（摘要或某一段）的累积状态。"""

    __slots__ = ("title", "cap", "acc", "forbidden", "capped", "started", "closed", "guard")

    def __init__(self, title: str, cap: int, evidence: str, fv: Optional[dict] = None) -> None:
        self.title = title
        self.cap = cap
        self.acc = ""
        self.forbidden = False
        self.capped = False
        self.started = False
        self.closed = False
        self.guard = _section_guard(evidence, fv)


def _safe_fallback(sp: "SectionSpec", fv: dict, note: str = "") -> tuple[str, str]:
    try:
        return sp.fallback(fv) + note, "template"
    except Exception as fb_err:  # noqa: BLE001  fallback 本身崩溃也只影响本段
        logger.warning("%s 段 fallback 失败：%s", sp.key, sanitize_err_text(fb_err))
        return f"（{sp.title}生成失败，数据可能异常，本段暂不展开。）", "error"


async def _llm_report_stream(
    state: ResearchState, specs: List["SectionSpec"], fv: dict
) -> tuple[tuple[str, str], list[tuple[str, str]]]:
    """一次 LLM 调用按序写完摘要与全部分析段，逐 token 路由到各部分并即时外发。

    返回 ((摘要, 来源), [(各段正文, 来源)…])，与 specs 一一对应；来源取值同 _llm_section。
    任一部分命中禁用词/为空 → 仅该部分回退规则模板；流中途失败 → 已写部分保留，其余回退。
    """
    from ...tools.context import _truncate_facts_by_segment
    from .section_stream import SectionStreamParser

    template = state.get("template", "equity_deep")
    task_id = state.get("task_id") or state.get("normalized_ticker", "")
    summary_fallback = _compose_summary_block(state, fv)
    order = [sp.key for sp in specs]
    insufficient_map: dict[str, tuple[str, str]] = {
        sp.key: (f"（{sp.title}所需数据不足，本报告不展开该部分。）", "insufficient")
        for sp in specs if not sp.has_data(fv)
    }
    results: dict[str, tuple[str, str]] = dict(insufficient_map)
    writable = [sp for sp in specs if sp.has_data(fv)]
    pending_insufficient = [sp for sp in specs if sp.key in insufficient_map]

    def _emit_insufficient(limit: int) -> None:
        """数据不足段在报告顺位上排在 limit 之前的，按顺位收口（保持自上而下的阅读顺序）。"""
        for sp in list(pending_insufficient):
            if order.index(sp.key) < limit:
                body, source = results[sp.key]
                _stream_push({"type": "report_section", "title": sp.title, "body": body, "source": source})
                pending_insufficient.remove(sp)

    thinks = _thinks(state)
    base_cap = max(120, int(getattr(settings, "report_section_max_chars", 420)))
    caps = [_SUMMARY_CAP] + [min(sp.max_chars, base_cap) for sp in writable]
    # 字数上限按字符算；中文约 1 字 ≈ 1 token，另加标题行与模型超写的余量（评审：1.3 倍偏紧）
    max_tokens = int(sum(caps) * 1.8) + 512 + (8192 if thinks else 0)
    llm = build_llm(streaming=True, max_tokens=max_tokens, override=state.get("llm_config"))
    if llm is None:
        _stream_push({"type": "research_summary_text", "text": summary_fallback})
        for sp in writable:
            results[sp.key] = _safe_fallback(sp, fv)
        for sp in specs:
            body, source = results[sp.key]
            _stream_push({"type": "report_section", "title": sp.title, "body": body, "source": source})
        return (summary_fallback, "template"), [results[sp.key] for sp in specs]

    budget = max(400, int(getattr(settings, "section_facts_max_chars", 2400)))
    facts_parts = [_summary_facts_block(state, fv)]
    for sp in writable:
        block, _cut = _truncate_facts_by_segment(sp.build_facts(fv), budget)
        facts_parts.append(f"【{sp.title}·事实块】\n{block}")
    evidence_block = "\n\n".join(facts_parts)
    q = _clean_query(state)
    if q:
        facts_parts.append(f"【用户重点关注】{q}（请在不超出上述各节事实块数字的前提下予以回应；无相关数据则如实说明未获取。）")
    facts_block = "\n\n".join(facts_parts)
    evidence = [evidence_block] * (1 + len(writable))
    plan = [(SUMMARY_HEADING, SUMMARY_STREAM_TASK)] + [(sp.title, SECTION_TASK.get(sp.key, "")) for sp in writable]
    lc, diag = build_report_section_context(
        system_prompt=report_stream_system_prompt(template, plan), facts_block=facts_block,
        profile=state.get("profile"), template=template,
        section="stream", obj_id=task_id, max_chars=len(facts_block) + 1,
    )
    t0 = time.perf_counter()

    section_titles = [_SUMMARY_ALIASES] + [
        _SECTION_ALIASES.get(sp.key, (sp.title,)) for sp in writable
    ]
    parts = [_Part(title, cap, block, fv) for title, cap, block in zip(
        [SUMMARY_HEADING, *(sp.title for sp in writable)], caps, evidence
    )]
    parser = SectionStreamParser(section_titles)
    splitter = ThinkTagSplitter()
    saw_reasoning = False
    thinking = ""
    last_think_push = 0.0
    cur = 0
    error = ""
    redacted_sections: dict[str, int] = {}

    def _push_thinking(force: bool = False) -> None:
        nonlocal last_think_push
        now = time.perf_counter()
        if thinking and (force or now - last_think_push >= _THINK_PUSH_INTERVAL_S):
            last_think_push = now
            _stream_push({"type": "report_thinking", "text": thinking[-160:], "chars": len(thinking)})

    def _start(i: int) -> None:
        part = parts[i]
        if part.started:
            return
        part.started = True
        if i > 0:
            _emit_insufficient(order.index(writable[i - 1].key))
            _stream_push({"type": "section_start", "title": part.title})

    def _close(i: int) -> None:
        part = parts[i]
        if part.closed:
            return
        part.closed = True
        final = part.guard.flush()
        final_forbidden = part.forbidden or final.compliance_triggered
        if final.visible_text and not final_forbidden:
            _push_token(i, final.visible_text)
        sanitized = part.guard.visible_text
        if i == 0:
            if final_forbidden:
                text, source = summary_fallback + "（模型输出未通过事实或用语核验，已使用事实摘要。）", "template"
            elif not sanitized.strip():
                text, source = summary_fallback, "template"
            else:
                text, _ = _bound_generated_text(sanitized, part.cap)
                if error and not text.endswith(("。", "！", "？", "…", "）", ")")):
                    text = text.rstrip("，、；：,: ") + "…"
                source = "llm"
                if part.guard.redactions > 0:
                    redacted_sections["投资摘要"] = part.guard.redactions
            results["__summary__"] = (text, source)
            _stream_push({"type": "research_summary_text", "text": text})
            return
        sp = writable[i - 1]
        if final_forbidden:
            body, source = _safe_fallback(sp, fv, "（模型输出未通过事实或用语核验，已使用事实模板。）")
        elif not sanitized.strip():
            body, source = _safe_fallback(sp, fv)
        else:
            body, _ = _bound_generated_text(sanitized, part.cap)
            if error and not body.endswith(("。", "！", "？", "…", "）", ")")):
                body = body.rstrip("，、；：,: ") + "…"
            source = "llm"
            if part.guard.redactions > 0:
                redacted_sections[sp.title] = part.guard.redactions
        results[sp.key] = (body, source)
        _stream_push({"type": "report_section", "title": sp.title, "body": body, "source": source})
        _stream_push(f"✓ {sp.title} 完成")

    def _push_token(i: int, token: str) -> None:
        if token:
            _stream_push(
                {"type": "summary_token", "text": token} if i == 0
                else {"type": "section_token", "title": parts[i].title, "text": token}
            )

    def _route(events) -> bool:
        """把解析器事件落到各部分；返回 False 表示可以提前结束（末段已写满/已判废）。"""
        nonlocal cur
        for kind, idx, text in events:
            if idx >= len(parts):
                continue
            if kind == "enter":
                for k in range(cur, idx):
                    _start(k)
                    _close(k)
                cur = idx
                _start(idx)
                continue
            part = parts[idx]
            _start(idx)
            if part.closed or part.forbidden or part.capped:
                continue
            tok = text if part.acc else text.lstrip()
            if not tok:
                continue
            part.acc += tok
            delta = part.guard.feed(tok)
            part.forbidden |= delta.compliance_triggered
            if part.forbidden:
                # 命中合规/数值硬拦截时立即收口并下发规则回退，避免静默冻结等待整章写完才闪现替换
                _close(idx)
            else:
                _push_token(idx, delta.visible_text)
                if (not thinks or saw_reasoning) and len(part.guard.visible_text) >= part.cap:
                    part.capped = True
                    _close(idx)
        last = parts[-1]
        return not (cur == len(parts) - 1 and (last.capped or last.forbidden))

    idle = _SECTION_TIMEOUT * (_REASONING_TIMEOUT_FACTOR if thinks else 1.0)
    # 总时长只是兜底上限（真正判死靠空闲超时）：慢中转 10 token/s 写完整份报告也要 4-5 分钟
    total = max(600.0, idle * (len(parts) + 1) * 2)
    _stream_push(f"开始撰写研究报告（单次流式：摘要 + {len(writable)} 段）…")
    try:
        async with _LLM_GATE:
            async with asyncio.timeout(total):
                it = llm.astream(lc).__aiter__()
                try:
                    while True:
                        try:
                            # 空闲超时：两个 chunk 之间静默过久才判死（思考型模型按倍率放宽），
                            # 不再用"整段总时长"误杀正在稳定吐字的长报告。
                            chunk = await asyncio.wait_for(it.__anext__(), timeout=idle)
                        except StopAsyncIteration:
                            tail, rc = splitter.flush()
                            thinking += rc
                            _route(parser.feed(tail) + parser.flush())
                            break
                        rc = (getattr(chunk, "additional_kwargs", None) or {}).get("reasoning_content")
                        if isinstance(rc, str) and rc:
                            saw_reasoning = True
                            thinking += rc
                            _push_thinking()
                        content, inline_rc = splitter.feed(_extract_token(chunk))
                        if splitter._saw_think_boundary:
                            saw_reasoning = True
                        if splitter.orphan_think_closed or bool((getattr(chunk, "additional_kwargs", None) or {}).get("orphan_think_closed")):
                            splitter.orphan_think_closed = False
                            # 网关预填 <think> 仅输出裸 </think> 时，若思考链内提前复述了 ## 小节标题，
                            # cur 可能已推进到 >0；必须全量归还到思考链并重置解析器与前端临时章节。
                            had_sec = any(p.started for p in parts[1:])
                            leaked_cot = "\n".join(p.acc for p in parts if p.acc)
                            if leaked_cot:
                                thinking += leaked_cot
                            for p, block in zip(parts, evidence):
                                p.acc = ""
                                p.started = False
                                p.closed = False
                                p.capped = False
                                p.forbidden = False
                                p.guard = _section_guard(block, fv)
                            cur = 0
                            results = dict(insufficient_map)
                            pending_insufficient[:] = [sp for sp in specs if sp.key in insufficient_map]
                            redacted_sections.clear()
                            parser = SectionStreamParser(section_titles)
                            _stream_push({"type": "research_summary_text", "text": ""})
                            if had_sec:
                                _stream_push({"type": "sections_reset"})
                                for sp in specs:
                                    _stream_push({"type": "section_queued", "title": sp.title})
                            _push_thinking(force=True)
                        if inline_rc:
                            saw_reasoning = True
                            thinking += inline_rc
                            _push_thinking()
                        if content and not _route(parser.feed(content)):
                            break
                finally:
                    aclose = getattr(it, "aclose", None)
                    if aclose is not None:
                        with contextlib.suppress(Exception):
                            await aclose()
    except Exception as e:  # noqa: BLE001  超时/网络/429：已写部分保留，其余回退模板
        error = sanitize_err_text(e)
        state["_llm_stream_error"] = error
        logger.warning("单次流式撰写中断，未完成部分回退模板：%s", error)
        _stream_push(f"⚠ 模型流式撰写中断（{error[:80]}），未完成章节已回退规则模板")

    if thinking:
        _push_thinking(force=True)
    for i in range(len(parts)):
        if not parts[i].closed:
            _start(i)
            _close(i)
    _emit_insufficient(len(order))
    if redacted_sections:
        state.setdefault("_redacted_sections", {}).update(redacted_sections)
    note = ",".join(f"{k}:{v}" for k, v in redacted_sections.items()) if redacted_sections else ""
    finalize_diag(diag, int((time.perf_counter() - t0) * 1000), error=error, note=note)

    summary = results.pop("__summary__", (summary_fallback, "template"))
    return summary, [results[sp.key] for sp in specs]


# ────────────────────────────────────────────────────────────
# summary_node：先生成可立即展示的事实摘要
# ────────────────────────────────────────────────────────────
async def summary_node(state: ResearchState, announce: bool = True) -> dict:
    """在详细段落开始前产出摘要，降低研究任务的首段等待时间。

    v1.6.0（审计 D4，注释与实现对齐）：出厂默认 report_use_llm_summary=False ——
    规则模板摘要先行，保证首屏可见速度；置 True 时走 LLM 撰写（口吻与详细段落统一），
    LLM 不可用自动回退模板。此前 docstring 声称"默认 True"与 config 实际值相矛盾。
    """
    t0 = time.perf_counter()
    findings = state.get("findings", [])
    # 已有 facts（prefetch 存好的）就在其上补齐，不整个重建——否则会丢掉 normalize_findings
    # 不认识的键（行业研究的 industry_valuation、以及 profile.name）。
    # 个股链路无影响：state.facts 本就是 prefetch_basics 里 normalize 出来的同一份。
    fv = dict(state.get("facts") or {})
    if not fv:
        fv = facts.normalize_findings(findings)
    fv["profile"] = fv.get("profile") or _find(findings, "profile")

    if not announce:
        # v1.8.0 单次流式：摘要由同一条模型流第一个写出，这里只归一化事实、备好规则兜底摘要
        summary = _compose_summary_block(state, fv)
    elif getattr(settings, "report_use_llm_summary", False):
        _stream_push("正在撰写投资摘要…")
        summary = await _llm_summary(state, fv)
        _stream_push("✓ 投资摘要完成")
    else:
        summary = _compose_summary_block(state, fv)

    return {
        "draft_summary": summary,
        "facts": fv,
        "timings": {"summary_ms": int((time.perf_counter() - t0) * 1000)},
    }


# ────────────────────────────────────────────────────────────
# report_node：模板驱动组装 + 多段并发 LLM 撰写
# ────────────────────────────────────────────────────────────
async def report_node(state: ResearchState) -> dict:
    findings = state.get("findings", [])
    # facts 由 summary_node 归一化；兼容单独调用 report_node 的旧路径。
    fv = dict(state.get("facts") or {})
    if not fv:
        fv = facts.normalize_findings(findings)
    fv["profile"] = fv.get("profile") or _find(findings, "profile")
    template = state.get("template", "equity_deep")
    quote = fv.get("quote", {})
    profile = fv.get("profile", {})
    ind_items = ((fv.get("industry_valuation") or {}).get("items") or []) if isinstance(fv.get("industry_valuation"), dict) else []
    ind_top_name = str(ind_items[0].get("name") or "") if ind_items and isinstance(ind_items[0], dict) else ""
    focus_stock_name = str(state.get("focus_stock_name") or "").strip()
    ind_display = str(state.get("industry_name") or "").strip() or ind_top_name
    if template == "industry" and focus_stock_name:
        name = f"{ind_display} · {focus_stock_name}" if ind_display else focus_stock_name
    else:
        name = (
            quote.get("name", "")
            or profile.get("name", "")
            or str(state.get("industry_name") or "")
            or ind_top_name
        )

    sections_t0 = time.perf_counter()
    specs = _section_specs(template, fv, state)
    # 取数完成即下发结构化骨架（财务表/催化剂/客观风险指标/证据预览/风险/来源/免责声明），
    # 让前端在正文开流前即完成最终排版占位，彻底消除 done 时 70%+ 报告内容突然闪现与页面跳动。
    _stream_push(build_report_scaffold(state, fv, findings))
    if _write_mode(state) == "stream":
        # v1.8.0 默认：单次流式（摘要 → 各段首尾相接逐 token 外发；思维链只出现一次）
        for spec in specs:
            _stream_push({"type": "section_queued", "title": spec.title})
        (summary, _summary_source), results = await _llm_report_stream(state, specs, fv)
    else:
        summary, results = await _write_sections_parallel(state, specs, fv)
    _stream_push("各段撰写完成，正在组装报告…")
    return _assemble_report(state, fv, findings, specs, results, summary, sections_t0, name)


async def _write_sections_parallel(state: ResearchState, specs: List[SectionSpec], fv: dict) -> tuple[str, list]:
    """旧的分段并行撰写（report_write_mode=parallel）：每段一次请求，并发闸限流。"""
    summary = state.get("draft_summary") or _compose_summary_block(state, fv)
    # v1.7.0：四段并行·并发 2（段间零依赖：各段事实块/system prompt 只来自 state+fv，
    # 后段不引用前段输出；决策史见 config.report_llm_concurrency）。机制仍是"逐段真流式"：
    # 先统一发 section_start 让前端把全部段落点亮为"撰写中"，段内由 _llm_section 逐 token
    # 发 section_token（并发=2 时两段打字机交错，前端按 title 键控分栏），每段完成即发
    # 权威 report_section 收口（乱序到达安全）。v1.5.0→v1.7.0：当年并行退串行是因家用 key
    # 成片 429，现以并发 2 + 闸（gate 在 timeout 外，排队不耗单段预算）折中。
    gate_n = max(1, int(getattr(settings, "report_llm_concurrency", 2)))
    _stream_push(f"开始撰写 {len(specs)} 段分析（{min(len(specs), gate_n)} 段并行）…")
    # v1.7.1：先统一发 section_queued（前端点亮全部段落为「排队中」），各段真正拿到
    # 并发闸时由 _llm_section 发 section_start（「撰写中/思考中」）—— 排队与撰写如实区分。
    for spec in specs:
        _stream_push({"type": "section_queued", "title": spec.title})

    async def _write_one(spec):
        try:
            result = await _llm_section(state, spec, fv)
        except Exception as exc:  # noqa: BLE001  单段独立降级的第二道网（第一道在 _llm_section 内）
            logger.warning("%s 段撰写异常：%s", spec.key, sanitize_err_text(exc))
            fb_body, fb_source = _safe_fallback(spec, fv, "（撰写异常，已回退模板。）")
            _stream_push({"type": "report_section", "title": spec.title, "body": fb_body, "source": fb_source})
            _stream_push(f"⚠ {spec.title} 撰写异常，回退模板")
            return exc
        body, source = result
        # 权威 body 收口：覆盖流式期间已展示的片段（截断/禁用词回退后以此为准）。
        # 按 title 键控，完成序乱序到达对前端无影响（Workspace 排序兜底）。
        _stream_push({"type": "report_section", "title": spec.title, "body": body, "source": source})
        _stream_push(f"✓ {spec.title} 完成")
        return result

    results = await asyncio.gather(*(_write_one(s) for s in specs), return_exceptions=True)
    return summary, list(results)


def _build_risk_metrics_section(findings: list) -> Optional[dict]:
    """基于 prefetch 已算好的 250 日风险指标构造确定性章节（流式骨架与终稿共用）。"""
    risk_metrics = _find(findings, "risk_metrics").get("risk") or {}
    if not risk_metrics:
        return None
    unsigned_pct = (
        lambda key: facts.pct(risk_metrics[key] * 100, 2, signed=False)
        if risk_metrics.get(key) is not None else facts.MISSING
    )
    signed_pct = (
        lambda key: facts.pct(risk_metrics[key] * 100, 2, signed=True)
        if risk_metrics.get(key) is not None else facts.MISSING
    )
    dd_span = ""
    if risk_metrics.get("drawdown_from") and risk_metrics.get("drawdown_to"):
        dd_span = f"（{risk_metrics['drawdown_from']} 至 {risk_metrics['drawdown_to']}）"
    sample_days = risk_metrics.get("sample_days")
    sample_str = f"近 {sample_days} 个交易日，" if sample_days else ""
    return {
        "title": "客观风险指标",
        "body": (
            f"年化波动率 {unsigned_pct('annualized_volatility')}，最大回撤 {signed_pct('max_drawdown')}{dd_span}，"
            f"Beta {facts.fmt(risk_metrics.get('beta'), 2)}，Sharpe {facts.fmt(risk_metrics.get('sharpe'), 2)}。"
            f"历史法 95% 日频 VaR {unsigned_pct('var_95')}，CVaR {unsigned_pct('cvar_95')}。"
            f"样本区间：{sample_str}截至 {risk_metrics.get('as_of') or '—'}，基准为沪深300，日频年化按 252 个交易日。"
        ),
    }


def _build_sources(state: dict) -> list[dict]:
    citations = state.get("citations", []) or []
    return [
        {"title": c.get("title", ""), "url": c.get("url", ""), "date": c.get("date", "")}
        for c in citations
    ] or [
        {"title": "akshare 行情与财务", "url": "akshare", "date": state.get("data_as_of", "")}
    ]


def build_report_scaffold(state: dict, fv: dict, findings: list) -> dict:
    """在正文开写前构造已确定就绪的报告结构化骨架事件。"""
    template = state.get("template", "equity_deep")
    return {
        "type": "report_scaffold",
        "as_of": state.get("data_as_of") or "—",
        "catalyst": _compose_catalyst(fv, template),
        "financials": fv.get("fins") or {"years": [], "rows": []},
        "risk_metrics_section": _build_risk_metrics_section(findings),
        "evidence_section": {
            "title": "证据分层与数据来源",
            "body": _section_evidence_traceback(findings, fv, {}, pending=True),
        },
        "risks": _compose_risks(state.get("risk_flags") or [], fv),
        "sources": _build_sources(state),
        "disclaimer": report_tool.DISCLAIMER,
    }


def _assemble_report(
    state: ResearchState,
    fv: dict,
    findings: list,
    specs: List[SectionSpec],
    results: list,
    summary: str,
    sections_t0: float,
    name: str,
) -> dict:
    """把各段结果组装成 ReportDoc + HTML（两种撰写模式共用）。"""
    template = state.get("template", "equity_deep")
    sections: list[dict] = []
    gen: dict[str, str] = {}
    for spec, res in zip(specs, results):
        if isinstance(res, BaseException):
            logger.warning("%s 段 gather 异常，回退模板：%s", spec.key, sanitize_err_text(res))
            # fallback 本身也可能抛异常（如数据源返回畸形 kline，_ma_arrangement 崩）。
            # 这里是"单段独立降级"的最后一道兜底：fallback 再崩，也只让这一段显示占位，
            # 绝不让整个报告因一段挂掉（此前无保护，fallback 一崩 report_node 直接抛异常，
            # 整份报告失败）。
            try:
                body, source = spec.fallback(fv) + "（撰写异常，已回退模板。）", "template"
            except Exception as fb_err:  # noqa: BLE001
                logger.warning("%s 段 fallback 也失败：%s", spec.key, sanitize_err_text(fb_err))
                body, source = f"（{spec.title}生成失败，数据可能异常，本段暂不展开。）", "error"
        else:
            body, source = res
        gen[spec.title] = source
        sections.append({"title": spec.title, "body": body})

    # 证据分层与数据来源（规则生成，不让模型写；如实上报每段的生成来源）
    risk_section = _build_risk_metrics_section(findings)
    if risk_section:
        sections.append(risk_section)
    evidence_body = _section_evidence_traceback(findings, fv, gen, state.get("_redacted_sections"))
    sections.append({
        "title": "证据分层与数据来源",
        "body": evidence_body,
    })

    catalyst = _compose_catalyst(fv, template)
    risks = _compose_risks(state.get("risk_flags") or [], fv)
    sections_ms = int((time.perf_counter() - sections_t0) * 1000)

    sources = _build_sources(state)

    # 行业研究：若指定了联合分析个股，则以该股票标准代码作为主 ticker（便于研报台账与跟踪）；
    # 纯行业研究保留申万行业代码（801735.SI），不经 to_market_ticker 改写。
    _focus_code = str(state.get("focus_stock_code") or "").strip()
    _raw_code = state.get("normalized_ticker") or state.get("code", "")
    _ticker = to_market_ticker(_focus_code) if _focus_code else (_raw_code if state.get("is_industry") else to_market_ticker(_raw_code))
    usable_quote = fv.get("quote") if facts.quote_usable(fv.get("quote")) else None
    doc = report_tool.build_doc(
        ticker=_ticker,
        name=name,
        template=template,
        summary=summary,
        catalyst=catalyst,
        financials=fv.get("fins", {"years": [], "rows": []}),
        sections=sections,
        risks=risks,
        sources=sources,
        as_of=state.get("data_as_of"),
        quote=usable_quote,
    )
    writable_sources = [src for src in gen.values() if src != "insufficient"]
    stream_err = str(state.get("_llm_stream_error") or "")
    if writable_sources and all(src != "llm" for src in writable_sources) and llm_available(state.get("llm_config")):
        doc["llm_degraded"] = True
        doc["llm_fallback_reason"] = stream_err or "模型调用未返回可用章节，已自动降级为本地事实模板"
    elif stream_err:
        doc["llm_degraded"] = True
        doc["llm_fallback_reason"] = stream_err

    try:
        html = report_tool.render_html(doc)
    except Exception as e:  # noqa: BLE001
        safe_err = sanitize_err_text(e)
        logger.error("报告渲染失败：%s", safe_err)
        safe_summary = html_lib.escape(str(doc.get("summary") or ""))
        html = f"<pre>{safe_summary}\n\n（报告排版渲染异常，已展示纯文本摘要）</pre>"

    doc["html"] = html
    return {
        "draft_report": doc,
        "facts": fv,
        "timings": {"report_sections_ms": sections_ms, "section_count": len(sections)},
    }
