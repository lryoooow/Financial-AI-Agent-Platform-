"""Regression tests for industry valuation timeout root cause and stock-targeted research."""

from __future__ import annotations

import asyncio
import json
import types

import pandas as pd
import pytest


def test_sws_primary_source_and_hot_theme_aliases(monkeypatch):
    """Shenwan official JSON parser populates all 3 levels and maps hot themes (人工智能/新能源汽车/创新药)."""
    from finresearch.cache import slow_cache
    from finresearch.tools import industry as ind

    for _, fn in ind._LEVELS:
        slow_cache.set(f"sw_industry:{fn}", None, ttl=0)
    slow_cache.set("sw_industry:source", None, ttl=0)

    sample_l1 = [
        {"swindexcode": "801750", "swindexname": "计算机", "bargaindate": "2026-12-04T08:00:00+08:00",
         "pe": "78.1", "pb": "3.85", "dp": "0.62", "markup": "1.25", "turnoverrate": "4.50"},
    ]
    sample_l2 = [
        {"swindexcode": "801752", "swindexname": "软件开发", "bargaindate": "2026-12-04T08:00:00+08:00",
         "pe": "75.33", "pb": "3.82", "dp": "0.51", "markup": "1.42", "turnoverrate": "5.11"},
        {"swindexcode": "801081", "swindexname": "半导体", "bargaindate": "2026-12-04T08:00:00+08:00",
         "pe": "44.43", "pb": "5.81", "dp": "0.45", "markup": "2.10", "turnoverrate": "3.90"},
        {"swindexcode": "801735", "swindexname": "光伏设备", "bargaindate": "2026-12-04T08:00:00+08:00",
         "pe": "45.31", "pb": "2.06", "dp": "1.20", "markup": "-0.30", "turnoverrate": "2.80"},
        {"swindexcode": "801095", "swindexname": "乘用车", "bargaindate": "2026-12-04T08:00:00+08:00",
         "pe": "24.10", "pb": "2.40", "dp": "1.90", "markup": "0.80", "turnoverrate": "2.10"},
        {"swindexcode": "801151", "swindexname": "化学制药", "bargaindate": "2026-12-04T08:00:00+08:00",
         "pe": "30.97", "pb": "2.56", "dp": "1.50", "markup": "0.55", "turnoverrate": "1.75"},
    ]
    sample_l3 = [
        {"swindexcode": "850811", "swindexname": "半导体设备", "bargaindate": "2026-12-04T08:00:00+08:00",
         "pe": "75.42", "pb": "9.68", "dp": "0.35", "markup": "3.20", "turnoverrate": "4.10"},
    ]

    def fake_fetch(session, index_type, start_date, end_date, headers, timeout=7.0):
        return {"一级行业": sample_l1, "二级行业": sample_l2, "三级行业": sample_l3}[index_type]

    monkeypatch.setattr(ind, "_fetch_sws_level", fake_fetch)

    assert ind._populate_all_levels_from_sws() is True

    ai = ind.search_industry("人工智能")
    assert ai["provenance"]["error"] is None
    assert ai["provenance"]["source"] == "swsresearch"
    assert ai["items"][0]["name"] == "软件开发"
    assert ai["items"][0]["pe_ttm"] == 75.33
    assert ai["items"][0]["as_of"] == "2026-12-04"
    assert ai.get("matched_via")

    # Suffix normalization: 半导体行业 -> 半导体
    semi = ind.search_industry("半导体行业")
    assert any(it["name"] == "半导体" for it in semi["items"])

    # Hot themes: 新能源汽车 / 创新药
    nev = ind.search_industry("新能源汽车")
    assert nev["items"][0]["name"] == "乘用车"
    pharma = ind.search_industry("创新药")
    assert pharma["items"][0]["name"] == "化学制药"


def test_legu_504_trips_breaker_without_retry_storm(monkeypatch):
    """HTTP 504 from legulegu.com must trip circuit breaker on first hit and not fall into 9x AkShare retry loop."""
    from finresearch.cache import slow_cache
    from finresearch.tools import industry as ind
    import requests

    for _, fn in ind._LEVELS:
        slow_cache.set(f"sw_industry:{fn}", None, ttl=0)
    monkeypatch.setattr(ind, "_LEGU_FAIL_AT", 0.0)
    monkeypatch.setattr(ind, "_populate_all_levels_from_sws", lambda: False)

    calls = {"count": 0}

    class FakeResp:
        status_code = 504
        text = "504 Gateway Time-out"

        def raise_for_status(self):
            raise requests.HTTPError("504")

    def fake_get(url, headers=None, timeout=5):
        calls["count"] += 1
        return FakeResp()

    monkeypatch.setattr(requests, "get", fake_get)

    with pytest.raises(ValueError, match="数据源暂不可用"):
        ind._rows("申万一级", "sw_index_first_info", retries=2)
    assert calls["count"] == 1

    # Subsequent call inside breaker window skips network completely
    with pytest.raises(ValueError, match="数据源暂不可用"):
        ind._rows("申万二级", "sw_index_second_info", retries=2)
    assert calls["count"] == 1


def test_market_totals_falls_back_to_ths_on_legu_failure(monkeypatch):
    """When legulegu market-activity fails, _market_totals falls back immediately to THS industry summary."""
    from finresearch.tools import market_breadth as mb

    monkeypatch.setattr(mb, "_LEGU_ACTIVITY_FAIL_AT", 0.0)
    fake_ak = types.SimpleNamespace(
        stock_market_activity_legu=lambda: (_ for _ in ()).throw(RuntimeError("504 Gateway Time-out")),
        stock_board_industry_summary_ths=lambda: pd.DataFrame([
            {"板块": "半导体", "上涨家数": 120, "下跌家数": 30},
            {"板块": "白酒", "上涨家数": 18, "下跌家数": 2},
        ]),
    )
    monkeypatch.setitem(__import__("sys").modules, "akshare", fake_ak)

    totals = mb._market_totals()
    assert totals["up"] == 138
    assert totals["down"] == 32
    assert totals["count"] == 170
    assert totals["provenance"]["source"] == "ths"


def test_industry_facts_omit_zero_constituents_and_show_sws_source():
    from finresearch.agents.workers.report import _render_industry_valuation_facts

    iv = {
        "items": [{
            "level": "申万二级", "name": "软件开发", "constituents": 0,
            "pe_ttm": 75.33, "pb": 3.82, "dividend_yield": 0.51, "change_pct": 1.42, "as_of": "2026-12-04",
        }],
        "levels_ok": 3, "levels_total": 3,
        "matched_via": "软件开发、IT服务Ⅱ", "requested_query": "人工智能",
        "provenance": {"source": "swsresearch"},
    }
    block = _render_industry_valuation_facts(iv)
    assert "0只成份" not in block
    assert "申万宏源研究" in block
    assert "截至2026-12-04" in block
    assert "软件开发" in block and "75.33" in block
    assert "人工智能" in block


def test_industry_with_focus_stock_produces_combined_report_and_direct_stock_promotion(monkeypatch):
    """Industry + focus_stock produces both industry landscape and focus stock sections; stock-only promotes to equity_deep."""
    from finresearch.agents.workers import report as rep_mod
    from finresearch.agents.deep import research_tools as rt_mod
    from finresearch.api import routes as routes_mod

    # 1) Stock-only inside industry template promotes to equity_deep
    captured = {}

    async def fake_create_task(req):
        captured["req"] = req
        return {
            "task_id": "t_promo",
            "code": req.code,
            "name": req.name,
            "template": req.template,
            "focus_stock": req.focus_stock,
        }

    monkeypatch.setattr(routes_mod, "_create_research_task", fake_create_task)
    monkeypatch.setattr(routes_mod, "_start_research_runtime", lambda tid, fn: None)

    out_promo = asyncio.run(routes_mod.create_research(
        routes_mod.ResearchRequest(code="", template="industry", focus_stock="贵州茅台")
    ))
    assert out_promo["template"] == "equity_deep"
    assert out_promo["code"] == "600519.SH"
    assert out_promo["name"] == "贵州茅台"
    assert out_promo["focus_stock"] is None

    # 2) Industry + focus_stock retains industry template and binds focus_stock
    out_combo = asyncio.run(routes_mod.create_research(
        routes_mod.ResearchRequest(code="人工智能", template="industry", focus_stock="寒武纪")
    ))
    assert out_combo["template"] == "industry"
    assert out_combo["code"] == "人工智能"
    assert out_combo["focus_stock"] == "688256.SH"
    assert "寒武纪" in out_combo["name"]

    # 3) prefetch_industry(industry_name, stock_code) + report_node produces BOTH landscape + focus_stock sections
    monkeypatch.setattr(rt_mod, "_search_industry", lambda name, limit=8: {
        "items": [{
            "level": "申万二级", "code": "801752.SI", "name": "软件开发", "constituents": 0,
            "pe_ttm": 75.33, "pb": 3.82, "dividend_yield": 0.51, "change_pct": 1.42, "as_of": "2026-12-04",
        }],
        "levels_ok": 3, "levels_total": 3, "matched_via": "软件开发", "requested_query": "人工智能",
        "provenance": {"source": "swsresearch", "endpoint": "sw_index_info", "fetched_at": "2026-12-07", "error": None},
    })
    monkeypatch.setattr(rt_mod, "_search_news", lambda q, limit=10: {
        "items": [{"title": "人工智能算力需求持续提升", "source": "公开资讯", "time": "2026-12-07", "url": "https://example.com/1"}],
        "provenance": {"source": "eastmoney", "error": None},
    })

    async def fake_entity(st):
        return {"normalized_ticker": "688256", "findings": []}

    async def fake_research(st):
        return {
            "findings": [
                {"key": "profile", "name": "寒武纪", "industry": "半导体"},
                {"key": "financials", "financials": {"years": ["2024", "2025"], "rows": [
                    {"name": "营业收入", "values": ["11.74亿", "25.00亿"]},
                    {"name": "营收同比", "values": ["+65.5%", "+112.9%"]},
                    {"name": "ROE", "values": ["-8.0%", "6.5%"]},
                ]}},
            ],
            "citations": [{"title": "[财报] 寒武纪财务指标", "url": "akshare", "date": "2025", "kind": "financials"}],
            "timings": {},
        }

    async def fake_market(st):
        return {
            "findings": [
                {"key": "quote", "quote": {
                    "code": "688256.SH", "name": "寒武纪", "price": 520.0, "change": 12.0, "changePct": 2.36,
                    "pe": 120.5, "pb": 18.2, "marketCap": "2180亿", "as_of": "2026-12-07 11:30:00",
                    "provenance": {"source": "sina", "error": None},
                }},
                {"key": "indicators", "items": [{"name": "MA5", "value": "510.00", "signal": "多头"}]},
            ],
            "risk_flags": [],
            "timings": {},
        }

    monkeypatch.setattr(rt_mod, "entity_node", fake_entity)
    monkeypatch.setattr(rt_mod, "research_node", fake_research)
    monkeypatch.setattr(rt_mod, "market_node", fake_market)
    monkeypatch.setattr(rep_mod, "llm_available", lambda cfg: False)

    tools = {t.name: t for t in rt_mod.build_research_tools("task_combo_1", "industry", None, {}, write_mode="stream")}
    res_pref = asyncio.run(tools["prefetch_industry"].ainvoke({"industry_name": "人工智能", "stock_code": "688256.SH"}))
    assert "688256.SH" in res_pref and "寒武纪" in res_pref

    res_comp = asyncio.run(tools["compose_report"].ainvoke({}))
    assert "报告已生成" in res_comp
    doc = rt_mod.get_stored("task_combo_1", "draft_report")
    assert doc is not None
    assert doc["ticker"] == "688256.SH"
    assert "人工智能" in doc["name"] and "寒武纪" in doc["name"]
    titles = [s["title"] for s in doc["sections"]]
    assert "行业景气与竞争格局" in titles
    assert "重点个股深度剖析" in titles
    assert doc["financials"]["years"] == ["2024", "2025"]
    rt_mod.clear_task("task_combo_1")


def test_list_models_supports_https_proxy_tunnel_and_ssrf_checks(monkeypatch):
    """list_models _PinnedHTTPSConn must tunnel via HTTP CONNECT when HTTPS_PROXY is set and still SSRF-check destination."""
    import socket
    import ssl
    import threading
    from finresearch.api import routes as routes_mod

    seen_requests: list[bytes] = []
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(2)
    proxy_port = srv.getsockname()[1]

    def _serve_proxy() -> None:
        try:
            srv.settimeout(5.0)
            conn, _ = srv.accept()
            with conn:
                conn.settimeout(5.0)
                buf = b""
                while b"\r\n\r\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    buf += chunk
                seen_requests.append(buf)
                conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                req2 = b""
                while b"\r\n\r\n" not in req2:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    req2 += chunk
                seen_requests.append(req2)
                body = b'{"data":[{"id":"deepseek-flash"}]}'
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                    + body
                )
        finally:
            srv.close()

    t = threading.Thread(target=_serve_proxy, daemon=True)
    t.start()

    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{proxy_port}")
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy_port}")
    monkeypatch.setattr(routes_mod, "_validate_models_endpoint_url", lambda raw, self_port=None: raw.rstrip("/") + "/models")

    validated_targets = []
    wrapped_server_hosts = []

    def fake_resolve_validate(host, port, **kwargs):
        validated_targets.append((host, port))
        return ["1.2.3.4"]

    class FakeCtx:
        post_handshake_auth = None

        def set_alpn_protocols(self, protocols):
            pass

        def wrap_socket(self, sock, server_hostname=None):
            wrapped_server_hosts.append(server_hostname)
            return sock

    monkeypatch.setattr(routes_mod, "resolve_and_validate_ips", fake_resolve_validate)
    monkeypatch.setattr(ssl, "create_default_context", lambda *a, **kw: FakeCtx())
    monkeypatch.setattr(ssl, "_create_default_https_context", lambda *a, **kw: FakeCtx())

    res = asyncio.run(routes_mod.list_models(routes_mod.ModelsRequest(base_url="https://api.deepseek.com", api_key="sk-test")))
    t.join(timeout=5.0)

    assert res["provenance"]["error"] is None
    assert [m["id"] for m in res["models"]] == ["deepseek-flash"]
    assert ("api.deepseek.com", 443) in validated_targets
    assert wrapped_server_hosts == ["api.deepseek.com"]
    assert any(b"CONNECT api.deepseek.com:443" in r for r in seen_requests)
    assert any(b"GET /models HTTP/1.1" in r for r in seen_requests)


def test_market_recap_formats_turnover_filters_foreign_news_and_dedups_sources(monkeypatch):
    """收盘复盘必须人性化展示成交额/放缩量、彻底消灭‘—（未获取）’刷屏、过滤外盘噪声并给出可读去重来源。"""
    import pandas as pd
    import akshare as ak
    from finresearch.engine import flows as flows_mod

    fake_news_df = pd.DataFrame([
        {"标题": "消息人士：预计日本央行将于12月加息25个基点", "发布时间": "2026-12-07 15:52:17", "链接": "https://finance.eastmoney.com/a/1.html"},
        {"标题": "印度NIFTY信息技术指数最新上涨4.5%", "发布时间": "2026-12-07 15:45:07", "链接": "https://finance.eastmoney.com/a/2.html"},
        {"标题": "某公司：首次回购A股股份24400股", "发布时间": "2026-12-07 15:40:00", "链接": "https://finance.eastmoney.com/a/3.html"},
        {"标题": "A股三大指数收跌 成交额缩量逾4500亿 消费股逆市走强", "发布时间": "2026-12-07 15:00:50", "链接": "https://finance.eastmoney.com/a/4.html"},
        {"标题": "中国央行连续第25个月增持黄金", "发布时间": "2026-12-07 16:03:12", "链接": "https://finance.eastmoney.com/a/5.html"},
    ])
    monkeypatch.setattr(ak, "stock_info_global_em", lambda: fake_news_df)
    cats = flows_mod._market_catalysts()
    titles = [c["title"] for c in cats]
    assert not any("日本央行" in t or "印度NIFTY" in t or "首次回购A股" in t for t in titles)
    assert titles[0] == "中国央行连续第25个月增持黄金" or "A股三大指数收跌" in titles[0]
    assert any("A股三大指数收跌" in t for t in titles)

    sample_data = {
        "indices": [
            {"code": "000001.SH", "name": "上证指数", "price": 3600.62, "changePct": -0.50, "amount": 733220670090.0, "as_of": "2026-12-07 15:35:57", "provenance": {"source": "sina"}},
            {"code": "399001.SZ", "name": "深证成指", "price": 10599.24, "changePct": -0.95, "amount": 841098561205.0, "as_of": "2026-12-07 15:00:03", "provenance": {"source": "sina"}},
        ],
        "breadth": {
            "up": 1534, "down": 3555, "flat": 132, "count": 5221, "limit_up": 53, "limit_down": 49,
            "turnover_yuan": 1574319231295.0, "previous_turnover_yuan": 2025157000000.0, "turnover_change_yuan": -450837768705.0,
            "trading_date": "2026-12-07", "comparison_date": "2026-12-04", "turnover_partial": False,
            "provenance": {"source": "legulegu", "fetched_at": "2026-12-07 16:00:00"},
            "turnover_provenance": {"note": "当日取自沪深指数快照成交额合计；上一交易日取自上交所/深交所官方统计"},
        },
        "turnover_dates": {"trading_date": "2026-12-07", "comparison_date": "2026-12-04"},
        "leaders": [{"code": "801120.SI", "name": "食品饮料", "changePct": 2.58, "net_flow_yuan": None}],
        "laggards": [{"code": "801770.SI", "name": "通信", "changePct": -4.56, "net_flow_yuan": None}],
        "fund_flows": {
            "source": "同花顺行业资金流", "source_key": "ths",
            "inflows": [{"name": "白酒", "changePct": 4.29, "net_flow_yuan": 2348000000.0, "leader": "金徽酒"}],
            "outflows": [{"name": "通信设备", "changePct": -3.58, "net_flow_yuan": -5999000000.0, "leader": "共进股份"}],
        },
        "items": cats,
    }
    doc = flows_mod._recap_doc(sample_data)
    all_body = doc["summary"] + "\n" + "\n".join(s["body"] for s in doc["sections"])
    assert "1574319231295" not in all_body
    assert "1.57 万亿元" in all_body
    assert "缩量 4,508.4 亿元" in all_body
    assert "同名东财板块主力净流入" not in all_body
    assert "白酒" in all_body and "+23.48 亿元" in all_body
    assert "涨停" in all_body and "53" in all_body
    assert not any(src["title"] == "sina" for src in doc["sources"])
    assert any("新浪财经直连" in src["title"] for src in doc["sources"])
    assert any("缩量" in r for r in doc["risks"])


def test_bid_ask_falls_back_to_sina_on_eastmoney_transport_error(monkeypatch):
    """东财五档接口连接断开时，get_bid_ask 必须自动切换到 Sina 免费直连五档。"""
    import akshare as ak
    from finresearch.tools import market as market_mod, market_provider as mp

    monkeypatch.setattr(market_mod, "_BID_ASK_EM_FAIL_AT", 0.0)
    monkeypatch.setattr(ak, "stock_bid_ask_em", lambda symbol: (_ for _ in ()).throw(ConnectionError("RemoteDisconnected")))
    monkeypatch.setattr(mp, "sina_bid_ask", lambda raw: {
        "asks": [{"label": "卖一", "price": 39.66, "vol": 1400, "lots": 14}],
        "bids": [{"label": "买一", "price": 39.64, "vol": 3500, "lots": 35}],
        "trading_date": "2026-12-07",
        "provenance": {"source": "sina", "endpoint": "hq.sinajs.cn", "error": None},
    })
    res = market_mod.get_bid_ask("601127.SH")
    assert res["provenance"]["source"] == "sina"
    assert res["provenance"]["error"] is None
    assert res["asks"][0]["price"] == 39.66 and res["bids"][0]["price"] == 39.64


def test_pure_industry_report_omits_false_quote_failure_and_tech_risk():
    """纯行业报告未取个股行情时，不得误报‘行情快照取数失败’或‘技术指标未触发’。"""
    from finresearch.agents.workers import report as rep_mod

    fv = {
        "quote": {},
        "fins": {"years": [], "rows": []},
        "indicators": [],
        "news": [{"title": "人工智能算力加速", "source": "公开资讯"}],
        "web": [],
        "industry_valuation": {
            "items": [{"level": "申万二级", "name": "软件开发", "pe_ttm": 75.33, "pb": 3.82, "as_of": "2026-12-04"}],
            "provenance": {"source": "swsresearch"},
        },
    }
    ev_text = rep_mod._section_evidence_traceback([], fv, {"行业景气与竞争格局": "llm"})
    assert "行情快照取数失败" not in ev_text
    assert "申万宏源研究" in ev_text
    risks = rep_mod._compose_risks([], fv)
    assert not any("技术指标" in r for r in risks)
    assert any("行业景气度" in r for r in risks)


def test_run_recap_research_streams_llm_analysis_with_numeric_guard(monkeypatch):
    """run_recap_research 接入真实单次流式 LLM 后应流式产出摘要、市场复盘与主线解读、次日观察重点且通过数值校验。"""
    import json
    from types import SimpleNamespace
    from finresearch.engine import flows as flows_mod
    from finresearch.agents.deep import research_tools as rt

    sample_data = {
        "indices": [
            {"code": "000001.SH", "name": "上证指数", "price": 3600.62, "changePct": -0.50, "amount": 733220670090.0, "as_of": "2026-12-07 15:35:57", "provenance": {"source": "sina"}},
            {"code": "399006.SZ", "name": "创业板指", "price": 2301.07, "changePct": -2.25, "amount": 382000360151.0, "as_of": "2026-12-07 15:00:03", "provenance": {"source": "sina"}},
        ],
        "breadth": {
            "up": 1534, "down": 3555, "flat": 132, "count": 5221, "limit_up": 53, "limit_down": 49,
            "turnover_yuan": 1574319231295.0, "previous_turnover_yuan": 2025157000000.0, "turnover_change_yuan": -450837768705.0,
            "trading_date": "2026-12-07", "comparison_date": "2026-12-04", "turnover_partial": False,
            "provenance": {"source": "legulegu", "fetched_at": "2026-12-07 16:00:00"},
            "turnover_provenance": {"note": "沪深两市日成交额统计"},
        },
        "turnover_dates": {"trading_date": "2026-12-07", "comparison_date": "2026-12-04"},
        "leaders": [{"code": "801120.SI", "name": "食品饮料", "changePct": 2.58, "net_flow_yuan": None}],
        "laggards": [{"code": "801770.SI", "name": "通信", "changePct": -4.56, "net_flow_yuan": None}],
        "fund_flows": {
            "source": "同花顺行业资金流", "source_key": "ths",
            "inflows": [{"name": "白酒", "changePct": 4.29, "net_flow_yuan": 2348000000.0, "leader": "金徽酒"}],
            "outflows": [{"name": "通信设备", "changePct": -3.58, "net_flow_yuan": -5999000000.0, "leader": "共进股份"}],
        },
        "items": [{"title": "A股三大指数收跌 成交额缩量逾4500亿", "time": "2026-12-07 15:00:50", "url": "https://finance.eastmoney.com/a/4.html"}],
    }

    async def fake_recap(_syms, _blocked):
        return sample_data

    class FakeLLM:
        async def astream(self, _msgs):
            chunks = [
                SimpleNamespace(content="", additional_kwargs={"reasoning_content": "先梳理指数与成交缩量格局。"}),
                SimpleNamespace(content="## 收盘复盘摘要\n上证指数收报 3600.62 点（-0.50%），创业板指回落 2.25%，全市场上涨 1,534 家、下跌 3,555 家，两市缩量至 1.57 万亿元。\n\n", additional_kwargs={}),
                SimpleNamespace(content="## 市场复盘与主线解读\n- **指数分化**：权重板块相对抗跌，成长方向承压。\n- **资金轮动**：白酒净流入 23.48 亿元，通信设备净流出 59.99 亿元。\n\n", additional_kwargs={}),
                SimpleNamespace(content="## 次日观察重点\n- 观察沪深两市成交额能否止跌回升。\n- 跟踪食品饮料消费主线持续性及科技板块企稳信号。\n", additional_kwargs={}),
            ]
            for c in chunks:
                yield c

    monkeypatch.setitem(flows_mod.PRESET_FLOWS, "market_recap", fake_recap)
    monkeypatch.setattr(flows_mod, "llm_available", lambda cfg: True)
    monkeypatch.setattr(flows_mod, "build_llm", lambda **kw: FakeLLM())

    async def _run():
        ev_types = []
        async for line in flows_mod.run_recap_research("recap_stream_1", set(), llm_config={"api_key": "sk-test", "model": "deepseek-flash"}):
            if line.startswith("data: "):
                ev_types.append(json.loads(line[6:]).get("type"))
        doc = rt.get_stored("recap_stream_1", "draft_report")
        rt.clear_task("recap_stream_1")
        return ev_types, doc

    ev_types, doc = asyncio.run(_run())
    assert "summary_token" in ev_types
    assert "section_token" in ev_types
    assert doc is not None
    assert not doc.get("llm_degraded")
    titles = [s["title"] for s in doc["sections"]]
    assert "市场复盘与主线解读" in titles
    assert "次日观察重点" in titles
    assert "宽基指数" in titles
    assert "申万一级行业与资金流向" in titles

