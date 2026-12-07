import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { motion } from "motion/react";
import {
  AlertCircle,
  ArrowRight,
  BookOpen,
  Building2,
  CheckCircle2,
  Clock3,
  FileBarChart2,
  FlaskConical,
  Loader2,
  MessageSquare,
  Play,
  Plus,
  Search,
  ShieldAlert,
  Sparkles,
  Square,
  Trash2,
  TrendingUp,
  X,
} from "lucide-react";
import {
  api,
  type LlmConfig,
  type ResearchTaskSummary,
  type StockHistoryItem,
} from "../../api/client";
import { TEMPLATES, type TemplateId } from "../../data/report";
import { ModelPicker, loadActiveLlm } from "../ModelPicker";
import { ResearchCard } from "../research/ResearchCard";
import { isImeKeyEvent } from "../../lib/ime";
import { isIndexCodeInput, resolveResearchTarget } from "../../lib/ticker";

export interface PendingResearch {
  code: string;
  name: string;
  nonce: number;
  template?: TemplateId;
  autoStart?: boolean;
}

interface ActiveModel {
  provider: string;
  model: string;
  accent: string;
}

interface CandidateStock {
  code: string;
  name: string;
  exchange?: string;
}

const TEMPLATE_META: Record<
  TemplateId,
  {
    icon: typeof TrendingUp;
      detail: string;
  }
> = {
  equity_deep: {
    icon: TrendingUp,
    detail: "自动拉取实时行情、60 日 K 线技术指标、多年财务报表与近期快讯，一次流式生成完整深度研报。",
  },
  industry: {
    icon: Building2,
    detail: "围绕申万行业分类梳理景气周期、估值水位与行业资讯，并可直接输入具体股票名称同步展开重点个股深度剖析。",
  },
  earnings: {
    icon: FileBarChart2,
    detail: "聚焦最新财报期营收、归母净利、ROE、毛利率与现金流变化，快速定位经营拐点。",
  },
  market_recap: {
    icon: FileBarChart2,
    detail: "汇总有时间戳的宽基指数、涨跌广度和申万一级行业表现。",
  },
  risk: {
    icon: ShieldAlert,
    detail: "从估值溢价、技术超买、波动率、流动性及基本面脆弱点排查潜在回撤情景与监测信号。",
  },
};

const HOT_STOCKS: { code: string; name: string }[] = [
  { code: "600519.SH", name: "贵州茅台" },
  { code: "300750.SZ", name: "宁德时代" },
  { code: "002594.SZ", name: "比亚迪" },
  { code: "600036.SH", name: "招商银行" },
  { code: "601318.SH", name: "中国平安" },
  { code: "000858.SZ", name: "五粮液" },
];

const HOT_INDUSTRIES = [
  "半导体",
  "光伏设备",
  "人工智能",
  "白酒",
  "新能源汽车",
  "创新药",
  "消费电子",
  "银行",
];

const FOCUS_PRESETS: Record<TemplateId, string[]> = {
  equity_deep: [
    "重点拆解毛利率与ROE变化趋势及可持续性",
    "评估当前PE/PB估值安全边际与分红回报",
    "梳理近期核心催化剂与主要下行风险",
    "对比同行业龙头公司的核心竞争壁垒",
  ],
  industry: [
    "判断当前行业处于景气周期的哪个阶段",
    "梳理产业链上下游利润分配与国产替代进展",
    "对比板块内核心龙头估值与盈利增速匹配度",
  ],
  earnings: [
    "核查营收与净利润增速背离或共振的核心原因",
    "分析经营性现金流与净利润的匹配质量",
    "判断单季毛利率与费用率是否出现拐点",
  ],
  market_recap: [],
  risk: [
    "排查高估值回撤、业绩不及预期与流动性风险",
    "核验历史价格区间与基本面变化的观测指标",
    "评估极端市场环境下的抗跌韧性",
  ],
};

function formatTaskTime(iso: string): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 16);
  const now = new Date();
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate();
  return sameDay
    ? d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false, timeZone: "Asia/Shanghai" })
    : d.toLocaleDateString("zh-CN", { month: "2-digit", day: "2-digit", timeZone: "Asia/Shanghai" });
}

function templateLabel(id: string): string {
  return TEMPLATES.find((t) => t.id === id)?.label ?? "深度研究";
}

export function ResearchHub({
  activeModel,
  visible = true,
  defaultTemplate = "equity_deep",
  pendingResearch,
  newTaskNonce = 0,
  onGoSettings,
  onOpenReports,
  onAskInChat,
  onReportGenerated,
  onRunningCountChange,
}: {
  activeModel: ActiveModel | null;
  visible?: boolean;
  defaultTemplate?: TemplateId;
  pendingResearch?: PendingResearch | null;
  newTaskNonce?: number;
  onGoSettings: () => void;
  onOpenReports: () => void;
  onAskInChat: (prompt: string) => void;
  onReportGenerated?: (r: { id: string; name: string; code: string; template: string; date: string; summary: string }) => void;
  onRunningCountChange?: (count: number) => void;
}) {
  const [template, setTemplate] = useState<TemplateId>(defaultTemplate);
  const [targetInput, setTargetInput] = useState("");
  const [pickedTarget, setPickedTarget] = useState<{ code: string; name: string } | null>(null);
  const [focusQuery, setFocusQuery] = useState("");
  const [llm, setLlm] = useState<LlmConfig | null>(() => loadActiveLlm());

  const [candidates, setCandidates] = useState<CandidateStock[]>([]);
  const [candidateIndex, setCandidateIndex] = useState(-1);
  const [searchingStock, setSearchingStock] = useState(false);
  const [dropdownOpen, setDropdownOpen] = useState(false);
  const [recentStocks, setRecentStocks] = useState<StockHistoryItem[]>([]);

  // 行业研究联动指定个股（输入股票名称即可搜索定位，不再只能分析行业领域）
  const [focusStockInput, setFocusStockInput] = useState("");
  const [pickedFocusStock, setPickedFocusStock] = useState<{ code: string; name: string } | null>(null);
  const [focusCandidates, setFocusCandidates] = useState<CandidateStock[]>([]);
  const [focusCandIdx, setFocusCandIdx] = useState(-1);
  const [searchingFocusStock, setSearchingFocusStock] = useState(false);
  const [focusDropdownOpen, setFocusDropdownOpen] = useState(false);

  // 顶栏常驻「搜股直达分析」输入框（无论当前在发起台还是任何任务卡片，都可直接输股名找股分析）
  const [quickStockInput, setQuickStockInput] = useState("");
  const [quickCandidates, setQuickCandidates] = useState<CandidateStock[]>([]);
  const [quickCandIdx, setQuickCandIdx] = useState(-1);
  const [searchingQuickStock, setSearchingQuickStock] = useState(false);
  const [quickDropdownOpen, setQuickDropdownOpen] = useState(false);
  const [quickHint, setQuickHint] = useState("");

  const [tasks, setTasks] = useState<ResearchTaskSummary[]>([]);
  const [taskFilter, setTaskFilter] = useState<"all" | "running" | "done">("all");
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const [pollWarning, setPollWarning] = useState("");

  const submittingRef = useRef(false);
  const searchSeqRef = useRef(0);
  const focusSearchSeqRef = useRef(0);
  const quickSearchSeqRef = useRef(0);
  const refreshSeqRef = useRef(0);
  const locallySettledRef = useRef<
    Map<string, { status: "done" | "error"; report_id?: string | null; name?: string; at: number }>
  >(new Map());
  const prevRunningIdsRef = useRef<Set<string>>(new Set());
  const notifiedReportIdsRef = useRef<Set<string>>(new Set());
  const onReportGeneratedRef = useRef(onReportGenerated);
  onReportGeneratedRef.current = onReportGenerated;
  const searchBoxRef = useRef<HTMLDivElement | null>(null);
  const focusStockBoxRef = useRef<HTMLDivElement | null>(null);
  const quickStockBoxRef = useRef<HTMLDivElement | null>(null);
  const targetInputRef = useRef<HTMLInputElement | null>(null);
  const handledPendingRef = useRef(0);
  const handledNewNonceRef = useRef(newTaskNonce);

  useEffect(() => {
    setTemplate(defaultTemplate);
  }, [defaultTemplate]);

  const settleTaskLocally = useCallback(
    (
      taskId: string,
      patch: { status: "done" | "error"; report_id?: string | null; name?: string; error?: string | null },
    ) => {
      locallySettledRef.current.set(taskId, {
        status: patch.status,
        report_id: patch.report_id,
        name: patch.name,
        at: Date.now(),
      });
      setTasks((prev) =>
        prev.map((t) =>
          t.id === taskId
            ? {
                ...t,
                status: patch.status,
                stage: patch.status,
                report_id: patch.report_id !== undefined ? patch.report_id : t.report_id,
                name: patch.name || t.name,
                error: patch.error !== undefined ? patch.error : t.error,
                updated_at: new Date().toISOString(),
              }
            : t,
        ),
      );
    },
    [],
  );

  const refreshTasks = useCallback(async () => {
    const seq = ++refreshSeqRef.current;
    try {
      const res = await api.researchTasks();
      if (seq !== refreshSeqRef.current) return [];
      const nowMs = Date.now();
      for (const [k, v] of locallySettledRef.current.entries()) {
        if (nowMs - v.at > 20_000) locallySettledRef.current.delete(k);
      }
      const rawList = Array.isArray(res.tasks) ? res.tasks : [];
      const list = rawList.map((t) => {
        const local = locallySettledRef.current.get(t.id);
        if (local && (t.status === "running" || t.status === "pending")) {
          return {
            ...t,
            status: local.status,
            stage: local.status,
            report_id: local.report_id ?? t.report_id,
            name: local.name || t.name,
          };
        }
        if (local && t.status === local.status) {
          locallySettledRef.current.delete(t.id);
        }
        return t;
      });

      // 检测后台完成（非当前打开卡片）的任务，通知报告库刷新（去重防止与卡片 onDone 重复触发）
      const prevRunning = prevRunningIdsRef.current;
      for (const t of list) {
        if (prevRunning.has(t.id) && t.status === "done" && t.report_id && !notifiedReportIdsRef.current.has(t.report_id)) {
          notifiedReportIdsRef.current.add(t.report_id);
          onReportGeneratedRef.current?.({
            id: t.report_id,
            name: t.name || t.code,
            code: t.code,
            template: templateLabel(t.template),
            date: t.updated_at || t.created_at,
            summary: "",
          });
        }
      }
      prevRunningIdsRef.current = new Set(
        list.filter((t) => t.status === "running" || t.status === "pending").map((t) => t.id),
      );

      setPollWarning("");
      setTasks(list);
      const runningCount = list.filter((t) => t.status === "running" || t.status === "pending").length;
      onRunningCountChange?.(runningCount);
      return list;
    } catch {
      if (seq === refreshSeqRef.current) {
        setPollWarning("任务队列状态同步延迟，已保留本地最新进度");
      }
      return [];
    }
  }, [onRunningCountChange]);

  const loadRecentStocks = useCallback(() => {
    api.marketHistory(6)
      .then((r) => setRecentStocks(r.recent || []))
      .catch(() => {});
  }, []);

  useEffect(() => {
    void refreshTasks();
    loadRecentStocks();
  }, [refreshTasks, loadRecentStocks]);

  useEffect(() => {
    if (!visible) return;
    void refreshTasks();
    loadRecentStocks();
  }, [visible, refreshTasks, loadRecentStocks]);

  // 有后台运行中任务时定时同步队列状态，确保左侧导航角标与任务栏实时准确
  const hasRunning = useMemo(
    () => tasks.some((t) => t.status === "running" || t.status === "pending"),
    [tasks],
  );
  useEffect(() => {
    const runningCount = tasks.filter((t) => t.status === "running" || t.status === "pending").length;
    onRunningCountChange?.(runningCount);
  }, [tasks, onRunningCountChange]);

  useEffect(() => {
    if (!hasRunning) return;
    const id = window.setInterval(() => {
      if (!document.hidden) void refreshTasks();
    }, 4000);
    const onVis = () => {
      if (!document.hidden) void refreshTasks();
    };
    document.addEventListener("visibilitychange", onVis);
    return () => {
      window.clearInterval(id);
      document.removeEventListener("visibilitychange", onVis);
    };
  }, [hasRunning, refreshTasks]);

  // 跨页面（如投研问答页内嵌研究）发起研究任务时即时同步左侧任务栏与角标
  useEffect(() => {
    const onCreated = () => {
      void refreshTasks();
    };
    window.addEventListener("finresearch:research-created", onCreated);
    return () => window.removeEventListener("finresearch:research-created", onCreated);
  }, [refreshTasks]);

  // 报告库删除报告时联动刷新任务队列
  useEffect(() => {
    const onDeleted = (e: Event) => {
      const detail = (e as CustomEvent<{ id?: string; taskId?: string }>).detail;
      void refreshTasks();
      if (detail?.taskId && detail.taskId === selectedTaskId) {
        setSelectedTaskId(null);
      }
    };
    window.addEventListener("finresearch:report-deleted", onDeleted);
    return () => window.removeEventListener("finresearch:report-deleted", onDeleted);
  }, [refreshTasks, selectedTaskId]);

  // 外部（如报告库「新建研究」）请求打开新建面板
  useEffect(() => {
    if (newTaskNonce !== handledNewNonceRef.current) {
      handledNewNonceRef.current = newTaskNonce;
      setSelectedTaskId(null);
      setError("");
      window.setTimeout(() => targetInputRef.current?.focus(), 60);
    }
  }, [newTaskNonce]);

  // 点击搜索框外部关闭候选下拉
  useEffect(() => {
    const onDocMouseDown = (e: MouseEvent) => {
      const target = e.target as Node;
      if (searchBoxRef.current && !searchBoxRef.current.contains(target)) {
        setDropdownOpen(false);
      }
      if (focusStockBoxRef.current && !focusStockBoxRef.current.contains(target)) {
        setFocusDropdownOpen(false);
      }
      if (quickStockBoxRef.current && !quickStockBoxRef.current.contains(target)) {
        setQuickDropdownOpen(false);
      }
    };
    document.addEventListener("mousedown", onDocMouseDown);
    return () => document.removeEventListener("mousedown", onDocMouseDown);
  }, []);

  // 主输入框实时搜股联想（全模板生效：即使在行业研究中输入股票名称也能自动识别 A 股）
  useEffect(() => {
    const q = targetInput.trim();
    if (!q || (pickedTarget && `${pickedTarget.name} (${pickedTarget.code})` === q)) {
      setCandidates([]);
      setSearchingStock(false);
      return;
    }
    if (template === "industry" && HOT_INDUSTRIES.includes(q)) {
      setCandidates([]);
      setDropdownOpen(false);
      setSearchingStock(false);
      return;
    }
    const seq = ++searchSeqRef.current;
    const timer = window.setTimeout(async () => {
      setSearchingStock(true);
      try {
        const res = await api.resolve(q);
        if (seq !== searchSeqRef.current) return;
        const list = (Array.isArray(res) ? res : []).slice(0, 8).map((item) => ({
          code: item.code,
          name: item.name,
          exchange: item.exchange,
        }));
        setCandidates(list);
        setCandidateIndex(-1);
        setDropdownOpen(list.length > 0);
      } catch {
        if (seq === searchSeqRef.current) setCandidates([]);
      } finally {
        if (seq === searchSeqRef.current) setSearchingStock(false);
      }
    }, 180);
    return () => window.clearTimeout(timer);
  }, [targetInput, template, pickedTarget]);

  // 行业研究「指定分析个股」搜索框实时联想
  useEffect(() => {
    if (template !== "industry") {
      setFocusCandidates([]);
      setFocusDropdownOpen(false);
      return;
    }
    const q = focusStockInput.trim();
    if (!q || (pickedFocusStock && `${pickedFocusStock.name} (${pickedFocusStock.code})` === q)) {
      setFocusCandidates([]);
      setSearchingFocusStock(false);
      return;
    }
    const seq = ++focusSearchSeqRef.current;
    const timer = window.setTimeout(async () => {
      setSearchingFocusStock(true);
      try {
        const res = await api.resolve(q);
        if (seq !== focusSearchSeqRef.current) return;
        const list = (Array.isArray(res) ? res : []).slice(0, 8).map((item) => ({
          code: item.code,
          name: item.name,
          exchange: item.exchange,
        }));
        setFocusCandidates(list);
        setFocusCandIdx(-1);
        setFocusDropdownOpen(list.length > 0);
      } catch {
        if (seq === focusSearchSeqRef.current) setFocusCandidates([]);
      } finally {
        if (seq === focusSearchSeqRef.current) setSearchingFocusStock(false);
      }
    }, 180);
    return () => window.clearTimeout(timer);
  }, [focusStockInput, template, pickedFocusStock]);

  // 顶栏常驻「搜股直达分析」实时联想
  useEffect(() => {
    const q = quickStockInput.trim();
    if (!q) {
      setQuickCandidates([]);
      setQuickDropdownOpen(false);
      setSearchingQuickStock(false);
      return;
    }
    const seq = ++quickSearchSeqRef.current;
    const timer = window.setTimeout(async () => {
      setSearchingQuickStock(true);
      try {
        const res = await api.resolve(q);
        if (seq !== quickSearchSeqRef.current) return;
        const list = (Array.isArray(res) ? res : []).slice(0, 8).map((item) => ({
          code: item.code,
          name: item.name,
          exchange: item.exchange,
        }));
        setQuickCandidates(list);
        setQuickCandIdx(-1);
        setQuickDropdownOpen(list.length > 0);
      } catch {
        if (seq === quickSearchSeqRef.current) setQuickCandidates([]);
      } finally {
        if (seq === quickSearchSeqRef.current) setSearchingQuickStock(false);
      }
    }, 180);
    return () => window.clearTimeout(timer);
  }, [quickStockInput]);

  const launchResearch = useCallback(
    async (opts: {
      rawTarget: string;
      tpl: TemplateId;
      queryText?: string;
      known?: { code: string; name: string } | null;
      focusStockRaw?: string;
      knownFocusStock?: { code: string; name: string } | null;
    }) => {
      if (submittingRef.current) return;
      const effectiveLlm = loadActiveLlm() ?? llm;
      const raw = opts.rawTarget.trim();
      const rawFocus = (opts.focusStockRaw || "").trim();
      if (!raw && !opts.known && !rawFocus && !opts.knownFocusStock && opts.tpl !== "market_recap") {
        setError(
          opts.tpl === "industry"
            ? "请输入行业名称（如「半导体」「人工智能」），或在下方直接输入股票名称（如「贵州茅台」「寒武纪」）进行分析。"
            : "请输入要研究的 A 股代码、名称或拼音首字母，如「600519」或「贵州茅台」。",
        );
        return;
      }

      submittingRef.current = true;
      setSubmitting(true);
      setError("");
      setQuickHint("");
      setDropdownOpen(false);
      setFocusDropdownOpen(false);
      setQuickDropdownOpen(false);
      try {
        let effectiveTpl: TemplateId = opts.tpl;
        let target: { code: string; name: string } | null = null;
        let focusTarget: { code: string; name: string } | null = null;

        if (opts.tpl === "market_recap") {
          target = { code: "market", name: "A 股收盘复盘" };
        } else if (opts.tpl === "industry") {
          // 1) 解析行业研究中用户指定的个股（若有）
          if (opts.knownFocusStock) {
            focusTarget = opts.knownFocusStock;
          } else if (rawFocus) {
            if (isIndexCodeInput(rawFocus)) {
              setError("指定分析个股仅支持 A 股个股 / ETF，不支持宽基指数代码。");
              return;
            }
            try {
              focusTarget = await resolveResearchTarget(rawFocus, "equity_deep");
            } catch (err) {
              const hits = await api.resolve(rawFocus, 8).catch(() => []);
              if (hits.length > 0) {
                setFocusCandidates(hits.map((h) => ({ code: h.code, name: h.name, exchange: h.exchange })));
                setFocusDropdownOpen(true);
              }
              setError(err instanceof Error ? err.message : String(err));
              return;
            }
            if (!focusTarget) {
              setError(`未匹配到真实 A 股标的：${rawFocus}`);
              return;
            }
          }

          // 2) 若仅填了指定个股（未填行业），直接启动完整「个股深度」分析
          if (!raw && focusTarget) {
            effectiveTpl = "equity_deep";
            target = focusTarget;
            focusTarget = null;
          } else if (raw && !focusTarget && !HOT_INDUSTRIES.includes(raw) && raw !== "机器人") {
            // 若用户直接在行业输入框里打了精确 A 股股票名称或 6 位股票代码（非 80/85 申万行业码），自动识别并分析该个股
            const isSixDigitStock = /^(?:(?:SH|SZ|BJ)\s*)?\d{6}(?:\.(?:SH|SZ|BJ))?$/i.test(raw) && !/^(?:80|85)\d{4}/.test(raw.replace(/\D/g, ""));
            const hits = await api.resolve(raw, 5).catch(() => []);
            const exactStock = hits.find(
              (h) => h.name.replace(/\s/g, "").toLowerCase() === raw.replace(/\s/g, "").toLowerCase(),
            );
            if (isSixDigitStock && hits.length === 1) {
              effectiveTpl = "equity_deep";
              target = { code: hits[0].code, name: hits[0].name };
            } else if (exactStock) {
              effectiveTpl = "equity_deep";
              target = { code: exactStock.code, name: exactStock.name };
            } else {
              target = { code: raw, name: raw };
            }
          } else if (raw) {
            target = {
              code: raw,
              name: focusTarget ? `${raw} · ${focusTarget.name}` : raw,
            };
          }
        } else {
          target = opts.known ?? null;
          if (!target) {
            if (isIndexCodeInput(raw)) {
              setError("当前个股模板仅支持 A 股个股 / ETF 研究（暂不支持 000001.SH / 399001 等宽基指数），请输入个股或切换为「行业研究」。");
              return;
            }
            try {
              target = await resolveResearchTarget(raw, opts.tpl);
            } catch (err) {
              const hits = await api.resolve(raw, 8).catch(() => []);
              if (hits.length > 0) {
                setCandidates(hits.map((h) => ({ code: h.code, name: h.name, exchange: h.exchange })));
                setDropdownOpen(true);
              }
              setError(err instanceof Error ? err.message : String(err));
              return;
            }
          }
        }

        if (!target) {
          setError(effectiveTpl === "industry" ? "请输入有效的行业名称或指定股票名称。" : `未匹配到真实 A 股标的：${raw}`);
          return;
        }

        const cleanQuery = (opts.queryText || "").trim() || undefined;
        const created = await api.createResearch(
          target.code,
          effectiveTpl,
          cleanQuery,
          effectiveLlm ?? undefined,
          { name: target.name, focusStock: focusTarget?.code },
        );

        const resolvedCode = created.code || target.code;
        const resolvedName = created.name || target.name;
        const resolvedTpl = (created.template || effectiveTpl) as TemplateId;
        const optimisticTask: ResearchTaskSummary = {
          id: created.task_id,
          code: resolvedCode,
          name: resolvedName,
          focus_stock: created.focus_stock ?? focusTarget?.code ?? null,
          template: resolvedTpl,
          query: cleanQuery ?? null,
          status: "running",
          stage: "pending",
          created_at: new Date().toISOString(),
          updated_at: new Date().toISOString(),
        };
        setTasks((prev) => [optimisticTask, ...prev.filter((x) => x.id !== created.task_id)]);
        setSelectedTaskId(created.task_id);
        setTargetInput("");
        setPickedTarget(null);
        setFocusStockInput("");
        setPickedFocusStock(null);
        setQuickStockInput("");
        setFocusQuery("");
        void refreshTasks();
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      } finally {
        submittingRef.current = false;
        setSubmitting(false);
      }
    },
    [llm, refreshTasks],
  );

  // 接收从「实时行情」页面一键带过来的标的
  useEffect(() => {
    if (!pendingResearch || handledPendingRef.current === pendingResearch.nonce) return;
    handledPendingRef.current = pendingResearch.nonce;
    const baseTpl = pendingResearch.template ?? template;
    const stockTpl: TemplateId = baseTpl === "industry" ? "equity_deep" : baseTpl;
    setTemplate(stockTpl);
    setPickedTarget({ code: pendingResearch.code, name: pendingResearch.name });
    setTargetInput(`${pendingResearch.name} (${pendingResearch.code})`);
    setSelectedTaskId(null);

    if (pendingResearch.autoStart !== false) {
      const effectiveLlm = llm ?? loadActiveLlm();
      if (effectiveLlm && effectiveLlm.api_key?.trim()) {
        void launchResearch({
          rawTarget: pendingResearch.code,
          tpl: stockTpl,
          known: { code: pendingResearch.code, name: pendingResearch.name },
        });
      } else {
        setError(`已为你选定「${pendingResearch.name} (${pendingResearch.code})」，请先配置模型 API Key 后即可一键启动研究。`);
      }
    }
  }, [pendingResearch, template, llm, launchResearch]);

  const activeTask = useMemo(
    () => (selectedTaskId ? tasks.find((t) => t.id === selectedTaskId) ?? null : null),
    [tasks, selectedTaskId],
  );

  const filteredTasks = useMemo(() => {
    if (taskFilter === "running") return tasks.filter((t) => t.status === "running" || t.status === "pending");
    if (taskFilter === "done") return tasks.filter((t) => t.status === "done");
    return tasks;
  }, [tasks, taskFilter]);

  const runningCount = useMemo(
    () => tasks.filter((t) => t.status === "running" || t.status === "pending").length,
    [tasks],
  );
  const doneCount = useMemo(() => tasks.filter((t) => t.status === "done").length, [tasks]);

  const quickStocks = useMemo(() => {
    if (recentStocks.length > 0) {
      const merged = recentStocks.map((s) => ({ code: s.code, name: s.name || s.code }));
      for (const h of HOT_STOCKS) {
        if (merged.length >= 6) break;
        if (!merged.some((m) => m.code === h.code)) merged.push(h);
      }
      return merged;
    }
    return HOT_STOCKS;
  }, [recentStocks]);

  async function handleDeleteTask(t: ResearchTaskSummary, e: React.MouseEvent) {
    e.stopPropagation();
    try {
      await api.deleteResearchTask(t.id);
      setTasks((prev) => prev.filter((x) => x.id !== t.id));
      if (selectedTaskId === t.id) setSelectedTaskId(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  async function handleCancelTask(t: ResearchTaskSummary, e: React.MouseEvent) {
    e.stopPropagation();
    try {
      await api.cancelResearch(t.id);
      await refreshTasks();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  const selectStockCandidate = (c: CandidateStock) => {
    if (template === "industry") {
      // 在行业研究主框搜到具体 A 股时，自动锁定为「指定分析个股」
      setPickedFocusStock({ code: c.code, name: c.name });
      setFocusStockInput(`${c.name} (${c.code})`);
      if (
        targetInput.trim().toLowerCase() === c.name.toLowerCase()
        || targetInput.trim().toUpperCase().startsWith(c.code.slice(0, 6))
      ) {
        setTargetInput("");
      }
      setDropdownOpen(false);
      setError("");
      return;
    }
    setPickedTarget({ code: c.code, name: c.name });
    setTargetInput(`${c.name} (${c.code})`);
    setDropdownOpen(false);
    setError("");
  };

  const selectFocusStockCandidate = (c: CandidateStock) => {
    setPickedFocusStock({ code: c.code, name: c.name });
    setFocusStockInput(`${c.name} (${c.code})`);
    setFocusDropdownOpen(false);
    setError("");
  };

  const launchQuickStock = async (known?: CandidateStock) => {
    const raw = known ? known.code : quickStockInput.trim();
    if (!raw) return;
    setQuickHint("");
    if (known) {
      await launchResearch({
        rawTarget: known.code,
        tpl: "equity_deep",
        known: { code: known.code, name: known.name },
      });
      return;
    }
    if (isIndexCodeInput(raw)) {
      setQuickHint("请输入 A 股个股名称或代码（如「贵州茅台」「600519」）。");
      return;
    }
    try {
      const target = await resolveResearchTarget(raw, "equity_deep");
      if (!target) {
        setQuickHint(`未找到匹配 A 股：${raw}`);
        return;
      }
      await launchResearch({
        rawTarget: target.code,
        tpl: "equity_deep",
        known: target,
      });
    } catch (e) {
      const hits = await api.resolve(raw, 8).catch(() => []);
      if (hits.length > 0) {
        setQuickCandidates(hits.map((h) => ({ code: h.code, name: h.name, exchange: h.exchange })));
        setQuickDropdownOpen(true);
      }
      setQuickHint(e instanceof Error ? e.message : String(e));
    }
  };

  return (
    <div className="h-full min-h-0 grid grid-cols-1 md:grid-cols-[272px_minmax(0,1fr)] overflow-hidden">
      {/* 左侧：深度研究任务队列与历史轨 */}
      <aside className="border-r border-border bg-card/50 flex flex-col min-h-0">
        <div className="p-3 border-b border-border space-y-2.5">
          <button
            type="button"
            onClick={() => {
              setSelectedTaskId(null);
              setError("");
              window.setTimeout(() => targetInputRef.current?.focus(), 40);
            }}
            className={`w-full flex items-center justify-center gap-1.5 rounded-lg px-3 py-2 text-xs font-medium transition-all ${
              selectedTaskId === null
                ? "bg-action text-gold-foreground shadow-sm"
                : "bg-gold/90 text-gold-foreground hover:bg-gold hover:brightness-105"
            }`}
          >
            <Plus className="size-3.5" strokeWidth={2.5} /> 新建深度研究任务
          </button>

          <div className="grid grid-cols-3 rounded-lg bg-secondary/60 p-0.5 text-[11px]">
            <button
              type="button"
              onClick={() => setTaskFilter("all")}
              className={`rounded-md py-1 transition-colors ${
                taskFilter === "all" ? "bg-card text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground"
              }`}
            >
              全部 ({tasks.length})
            </button>
            <button
              type="button"
              onClick={() => setTaskFilter("running")}
              className={`rounded-md py-1 transition-colors ${
                taskFilter === "running" ? "bg-card text-gold shadow-sm" : "text-muted-foreground hover:text-foreground"
              }`}
            >
              进行中 ({runningCount})
            </button>
            <button
              type="button"
              onClick={() => setTaskFilter("done")}
              className={`rounded-md py-1 transition-colors ${
                taskFilter === "done" ? "bg-card text-down shadow-sm" : "text-muted-foreground hover:text-foreground"
              }`}
            >
              已完成 ({doneCount})
            </button>
          </div>
        </div>

        <div className="flex-1 overflow-y-auto overscroll-contain p-2 space-y-1">
          {pollWarning && (
            <div className="mx-1 mb-1 rounded-md border border-gold/25 bg-gold/10 px-2 py-1 text-[10.5px] text-gold">
              {pollWarning}
            </div>
          )}
          {filteredTasks.length === 0 && (
            <div className="px-3 py-10 text-center space-y-2">
              <FlaskConical className="size-6 text-muted-foreground/40 mx-auto" />
              <p className="text-xs text-muted-foreground">
                {taskFilter === "running"
                  ? "当前没有正在运行的研究任务"
                  : taskFilter === "done"
                    ? "暂无已完成的研究任务"
                    : "在右侧选择模板并输入股票或行业，即可启动第一份深度研报"}
              </p>
            </div>
          )}

          {filteredTasks.map((t) => {
            const isSelected = selectedTaskId === t.id;
            const isRunning = t.status === "running" || t.status === "pending";
            const displayName = t.name && t.name !== t.code ? t.name : t.code;
            const showCode = t.focus_stock || (t.name && t.name !== t.code ? t.code : "");
            return (
              <div
                key={t.id}
                onClick={() => {
                  setSelectedTaskId(t.id);
                  setError("");
                }}
                className={`group rounded-lg px-2.5 py-2.5 cursor-pointer border transition-colors ${
                  isSelected
                    ? "bg-accent border-gold/40"
                    : "border-transparent hover:bg-secondary/60"
                }`}
              >
                <div className="flex items-center gap-2">
                  {isRunning ? (
                    <Loader2 className="size-3.5 text-gold animate-spin shrink-0" />
                  ) : t.status === "done" ? (
                    <CheckCircle2 className="size-3.5 text-down shrink-0" />
                  ) : (
                    <AlertCircle className="size-3.5 text-up shrink-0" />
                  )}
                  <span className="text-xs font-medium truncate flex-1">{displayName}</span>
                  <span className="text-[10px] px-1.5 py-0.5 rounded bg-secondary text-muted-foreground shrink-0">
                    {templateLabel(t.template)}
                  </span>
                </div>

                <div className="mt-1 pl-5.5 flex items-center justify-between gap-2 text-[10.5px] text-muted-foreground">
                  <span className="truncate font-mono">
                    {showCode || (isRunning ? "实时撰写中…" : t.status === "done" ? "已归档入库" : "未完成")}
                  </span>
                  <div className="flex items-center gap-1 shrink-0">
                    <span className="text-[10px] text-muted-foreground/70">{formatTaskTime(t.updated_at || t.created_at)}</span>
                    {isRunning && (
                      <button
                        type="button"
                        aria-label={"取消 " + displayName + " 研究任务"}
                        onClick={(e) => void handleCancelTask(t, e)}
                        title="取消该任务"
                        className="opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 [@media(hover:none)]:opacity-100 p-0.5 rounded hover:bg-destructive/15 text-muted-foreground hover:text-destructive transition-all"
                      >
                        <Square className="size-3 fill-current" />
                      </button>
                    )}
                    {!isRunning && !t.report_id && (
                      <button
                        type="button"
                        aria-label={"清理 " + displayName + " 未完成记录"}
                        onClick={(e) => void handleDeleteTask(t, e)}
                        title="清理该条未完成记录"
                        className="opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 [@media(hover:none)]:opacity-100 p-0.5 rounded hover:bg-destructive/15 text-muted-foreground hover:text-destructive transition-all"
                      >
                        <Trash2 className="size-3" />
                      </button>
                    )}
                  </div>
                </div>

                {t.query && (
                  <p className="mt-1 pl-5.5 text-[10.5px] text-muted-foreground/80 truncate" title={t.query}>
                    关注：{t.query}
                  </p>
                )}
              </div>
            );
          })}
        </div>
      </aside>

      {/* 右侧：深度研究主工作区 */}
      <section className="flex flex-col min-h-0 overflow-hidden bg-background">
        {/* 顶栏（含常驻「直达个股分析」搜股条：任何视图下都可直接输入股票名称找股并分析） */}
        <header className="px-5 py-3 border-b border-border flex flex-wrap items-center justify-between gap-3 shrink-0 bg-card/30">
          <div className="flex items-center gap-2.5 min-w-0">
            <div className="grid place-items-center size-8 rounded-lg bg-gold/15 border border-gold/30 text-gold shrink-0">
              <FlaskConical className="size-4" />
            </div>
            <div className="min-w-0">
              <div className="flex items-center gap-2">
                <h1 className="text-sm font-semibold truncate">深度研究任务台</h1>
                <span className="hidden lg:inline-flex items-center gap-1 rounded-full bg-gold/12 border border-gold/30 px-2 py-0.5 text-[10px] text-gold">
                  <Sparkles className="size-2.5" /> 多源实盘数据 · 流式成稿
                </span>
              </div>
              <p className="text-[11px] text-muted-foreground truncate">
                输入股票名称或代码即可定位个股深度剖析，也支持行业与重点个股联动研究
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2 flex-1 sm:flex-initial justify-end min-w-[260px]">
            <div className="relative flex-1 sm:w-80" ref={quickStockBoxRef}>
              <div className="flex items-center gap-1.5 rounded-lg bg-input border border-border focus-within:border-gold/60 pl-2.5 pr-1.5 py-1 transition-colors">
                <Search className="size-3.5 text-gold shrink-0" />
                <input
                  id="research-quick-stock-input"
                  value={quickStockInput}
                  onChange={(e) => {
                    setQuickStockInput(e.target.value);
                    if (quickHint) setQuickHint("");
                  }}
                  onFocus={() => {
                    if (quickCandidates.length > 0) setQuickDropdownOpen(true);
                  }}
                  onKeyDown={(e) => {
                    if (isImeKeyEvent(e.nativeEvent)) return;
                    if (e.key === "Escape") {
                      setQuickDropdownOpen(false);
                      return;
                    }
                    if (quickCandidates.length && quickDropdownOpen && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
                      e.preventDefault();
                      const step = e.key === "ArrowDown" ? 1 : -1;
                      setQuickCandIdx((idx) => (idx < 0 ? (step === 1 ? 0 : quickCandidates.length - 1) : (idx + step + quickCandidates.length) % quickCandidates.length));
                      return;
                    }
                    if (e.key === "Enter") {
                      e.preventDefault();
                      if (quickDropdownOpen && quickCandidates[quickCandIdx]) {
                        void launchQuickStock(quickCandidates[quickCandIdx]);
                        return;
                      }
                      void launchQuickStock();
                    }
                  }}
                  placeholder="直接输入股票名称/代码找股分析…"
                  className="w-full min-w-0 bg-transparent text-xs outline-none placeholder:text-muted-foreground"
                  spellCheck={false}
                />
                {searchingQuickStock && <Loader2 className="size-3.5 animate-spin text-muted-foreground shrink-0" />}
                <button
                  type="button"
                  disabled={submitting || !quickStockInput.trim()}
                  onClick={() => void launchQuickStock()}
                  className="shrink-0 rounded-md bg-gold px-2.5 py-1 text-[11px] font-medium text-gold-foreground hover:brightness-110 disabled:opacity-45 disabled:cursor-not-allowed transition-all"
                >
                  分析个股
                </button>
              </div>
              {quickHint && (
                <p className="mt-1 text-[10.5px] text-destructive px-1">{quickHint}</p>
              )}
              {quickDropdownOpen && quickCandidates.length > 0 && (
                <div className="absolute z-30 left-0 right-0 mt-1 rounded-xl border border-border bg-popover shadow-lg overflow-hidden">
                  <div className="px-3 py-1.5 text-[10px] text-muted-foreground border-b border-border/60 bg-secondary/30">
                    点击股票立即启动完整深度分析
                  </div>
                  {quickCandidates.map((c, index) => (
                    <button
                      key={c.code}
                      type="button"
                      onClick={() => void launchQuickStock(c)}
                      className={"w-full flex items-center justify-between px-3 py-2 text-xs hover:bg-accent transition-colors text-left " + (index === quickCandIdx ? "bg-accent" : "")}
                    >
                      <div className="flex items-center gap-2 min-w-0">
                        <span className="font-medium text-foreground truncate">{c.name}</span>
                        {c.exchange && (
                          <span className="text-[10px] px-1.5 py-0.5 rounded bg-secondary text-muted-foreground shrink-0">{c.exchange}</span>
                        )}
                      </div>
                      <span className="font-mono text-muted-foreground shrink-0 ml-2">{c.code}</span>
                    </button>
                  ))}
                </div>
              )}
            </div>

            <div className="flex items-center gap-2 shrink-0 sm:hidden">
              <ModelPicker active={activeModel} onGoSettings={onGoSettings} onChange={setLlm} />
            </div>
          </div>
        </header>

        {/* 主体内容区 */}
        <div className="flex-1 overflow-y-auto overscroll-contain px-3 py-2.5">
          {activeTask ? (
            /* ── 视图 B：单任务实时流式/成品阅读视图 ── */
            <div className="mx-auto max-w-4xl space-y-3.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    onClick={() => {
                      setSelectedTaskId(null);
                      setError("");
                    }}
                    className="flex items-center gap-1.5 rounded-lg border border-border bg-card hover:bg-secondary/60 px-3 py-1.5 text-xs transition-colors"
                  >
                    <Plus className="size-3.5 text-gold" /> 再建一份深度研究
                  </button>
                  {activeTask.query && (
                    <span className="inline-flex items-center gap-1.5 rounded-lg border border-gold/25 bg-accent/40 px-2.5 py-1 text-xs text-foreground/85">
                      <Sparkles className="size-3 text-gold shrink-0" />
                      <span className="truncate max-w-md">研究关注：{activeTask.query}</span>
                    </span>
                  )}
                </div>

                <div className="flex items-center gap-2">
                  {activeTask.status === "done" && (
                    <button
                      type="button"
                      onClick={() => {
                        const who =
                          activeTask.name && activeTask.name !== activeTask.code
                            ? `${activeTask.name}（${activeTask.code}）`
                            : activeTask.code;
                        onAskInChat(
                          `结合刚刚生成的《${who} · ${templateLabel(activeTask.template)}》研究报告，请进一步帮我深入分析：`,
                        );
                      }}
                      className="flex items-center gap-1.5 rounded-lg bg-gold/15 border border-gold/35 hover:bg-gold/25 px-3 py-1.5 text-xs text-gold transition-colors"
                    >
                      <MessageSquare className="size-3.5" /> 去投研问答追问此报告
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={onOpenReports}
                    className="flex items-center gap-1.5 rounded-lg border border-border bg-card hover:bg-secondary/60 px-3 py-1.5 text-xs text-muted-foreground hover:text-foreground transition-colors"
                  >
                    <BookOpen className="size-3.5" /> 打开报告库
                  </button>
                </div>
              </div>

              <ResearchCard
                key={activeTask.id}
                defaultTrailOpen={activeTask.status === "running" || activeTask.status === "pending"}
                initialStatus={activeTask.status}
                initialReportId={activeTask.report_id}
                initialError={activeTask.error}
                onGoSettings={onGoSettings}
                research={{
                  task_id: activeTask.id,
                  code: activeTask.code,
                  template: activeTask.template,
                  name: activeTask.name || activeTask.code,
                }}
                onStatusChange={(p) => {
                  if (p === "done" || p === "error") {
                    settleTaskLocally(activeTask.id, { status: p });
                    void refreshTasks();
                  } else if (p === "running") {
                    locallySettledRef.current.delete(activeTask.id);
                    void refreshTasks();
                  }
                }}
                onDone={(r) => {
                  settleTaskLocally(activeTask.id, {
                    status: "done",
                    report_id: r.id,
                    name: r.name,
                  });
                  void refreshTasks();
                  if (!notifiedReportIdsRef.current.has(r.id)) {
                    notifiedReportIdsRef.current.add(r.id);
                    onReportGenerated?.(r);
                  }
                }}
              />
            </div>
          ) : (
            /* ── 视图 A：深度研究发起台（Launchpad） ── */
            <div className="mx-auto max-w-4xl space-y-3">
              {/* 错误或引导横幅 */}
              {error && (
                <div className="rounded-xl border border-destructive/40 bg-destructive/10 px-4 py-3 text-xs text-destructive flex items-center justify-between gap-3">
                  <div className="flex items-center gap-2">
                    <AlertCircle className="size-4 shrink-0" />
                    <span>{error}</span>
                  </div>
                  {error.includes("模型配置") || error.includes("API Key") ? (
                    <button
                      type="button"
                      onClick={onGoSettings}
                      className="shrink-0 rounded-lg bg-gold px-3 py-1.5 text-xs font-medium text-gold-foreground hover:brightness-110 transition-all"
                    >
                      去配置 API Key →
                    </button>
                  ) : null}
                </div>
              )}

              {/* 第一步：研究范式选择 */}
              <div className="space-y-2.5">
                <div className="flex items-center justify-between">
                  <h2 className="text-sm font-medium">
                    选择深度研究模板
                  </h2>
                </div>

                <div className="grid grid-cols-2 gap-1.5 lg:grid-cols-5">
                  {TEMPLATES.map((t) => {
                    const chosen = template === t.id;
                    const meta = TEMPLATE_META[t.id];
                    const Icon = meta.icon;
                    return (
                      <button
                        key={t.id}
                        type="button"
                        onClick={() => {
                          setTemplate(t.id);
                          setError("");
                          if (t.id === "industry" && pickedTarget) {
                            // 切到行业研究时不丢弃已选股票，自动转入「指定分析个股」
                            setPickedFocusStock(pickedTarget);
                            setFocusStockInput(`${pickedTarget.name} (${pickedTarget.code})`);
                            setPickedTarget(null);
                            setTargetInput("");
                          } else if (t.id !== "industry" && t.id !== "market_recap" && pickedFocusStock && !pickedTarget) {
                            setPickedTarget(pickedFocusStock);
                            setTargetInput(`${pickedFocusStock.name} (${pickedFocusStock.code})`);
                          }
                        }}
                        aria-pressed={chosen}
                        className={`text-left rounded-md border px-2 py-2 transition-colors ${
                          chosen
                            ? "border-gold bg-accent/60 shadow-sm"
                            : "border-border bg-card hover:border-gold/35 hover:bg-secondary/30"
                        }`}
                      >
                        <div className="flex items-center gap-1.5">
                          <Icon className={"size-4 shrink-0 " + (chosen ? "text-gold" : "text-muted-foreground")} />
                          <span className={chosen ? "text-gold" : "text-foreground"}>{t.label}</span>
                        </div>
                      </button>
                    );
                  })}
                </div>
                <p className="text-xs text-muted-foreground">{TEMPLATE_META[template].detail}</p>
              </div>

              {/* 第二步：研究标的输入 + 智能联想 */}
              <div className="rounded-lg border border-border bg-card p-3 space-y-2.5">
                {template === "market_recap" && (
                  <div className="rounded-lg border border-border/70 bg-secondary/30 px-3 py-2 flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
                    <span>收盘复盘将汇总宽基指数、涨跌广度与申万一级行业；如需分析具体个股，可直接在顶部搜股栏输入股票名称。</span>
                    <button
                      type="button"
                      onClick={() => {
                        setTemplate("equity_deep");
                        window.setTimeout(() => targetInputRef.current?.focus(), 40);
                      }}
                      className="shrink-0 text-gold hover:underline font-medium"
                    >
                      切换到个股深度 →
                    </button>
                  </div>
                )}

                <div className="space-y-2" ref={searchBoxRef} hidden={template === "market_recap"}>
                  <label htmlFor="research-target-input" className="text-xs font-medium text-foreground/90 flex items-center gap-2">
                    {template === "industry"
                      ? "输入目标行业或赛道（也可直接输入股票名称自动识别）"
                      : "输入目标股票 / ETF（支持代码、简称、拼音首字母）"}
                  </label>

                  <div className="relative">
                    <div className="flex items-center gap-2 rounded-lg bg-input border border-border focus-within:border-gold/60 px-3 py-2.5 transition-colors">
                      <Search className="size-4 text-gold shrink-0" />
                      <input
                        id="research-target-input"
                        ref={targetInputRef}
                        value={targetInput}
                        onChange={(e) => {
                          setTargetInput(e.target.value);
                          setPickedTarget(null);
                          if (error) setError("");
                        }}
                        onFocus={() => {
                          if (candidates.length > 0) setDropdownOpen(true);
                        }}
                        onKeyDown={(e) => {
                          if (isImeKeyEvent(e.nativeEvent)) return;
                          if (e.key === "Escape") {
                            setDropdownOpen(false);
                            return;
                          }
                          if (candidates.length && dropdownOpen && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
                            e.preventDefault();
                            const step = e.key === "ArrowDown" ? 1 : -1;
                            setCandidateIndex((index) => index < 0 ? (step === 1 ? 0 : candidates.length - 1) : (index + step + candidates.length) % candidates.length);
                            return;
                          }
                          if (e.key === "Enter") {
                            e.preventDefault();
                            if (dropdownOpen && candidates[candidateIndex]) {
                              selectStockCandidate(candidates[candidateIndex]);
                              return;
                            }
                            void launchResearch({
                              rawTarget: pickedTarget ? pickedTarget.code : targetInput,
                              tpl: template,
                              queryText: focusQuery,
                              known: pickedTarget,
                              focusStockRaw: pickedFocusStock ? pickedFocusStock.code : focusStockInput,
                              knownFocusStock: pickedFocusStock,
                            });
                          }
                        }}
                        placeholder={
                          template === "industry"
                            ? "输入行业名称（如：人工智能、半导体、光伏设备）或直接输入股票名称…"
                            : "输入 600519、贵州茅台 或 gzmt，可从下拉列表点选精确标的…"
                        }
                        className="w-full bg-transparent text-sm outline-none placeholder:text-muted-foreground"
                        spellCheck={false}
                      />
                      {searchingStock && <Loader2 className="size-4 animate-spin text-muted-foreground shrink-0" />}
                      {pickedTarget && (
                        <span className="shrink-0 rounded bg-gold/15 border border-gold/35 px-2 py-0.5 text-[11px] font-mono text-gold">
                          已锁定 {pickedTarget.code}
                        </span>
                      )}
                    </div>

                    {/* 联想候选下拉框（全模板支持：行业研究中输入股票名称也能立刻命中具体 A 股） */}
                    {dropdownOpen && candidates.length > 0 && (
                      <div className="absolute z-20 left-0 right-0 mt-1 rounded-xl border border-border bg-popover shadow-lg overflow-hidden">
                        {template === "industry" && (
                          <div className="px-3.5 py-1.5 text-[10.5px] text-gold bg-gold/10 border-b border-border/60">
                            匹配到 A 股个股 · 点选即可锁定为分析标的
                          </div>
                        )}
                        {candidates.map((c, index) => (
                          <button
                            key={c.code}
                            type="button"
                            onClick={() => selectStockCandidate(c)}
                            className={"w-full flex items-center justify-between px-3.5 py-2 text-xs hover:bg-accent transition-colors text-left " + (index === candidateIndex ? "bg-accent" : "")}
                          >
                            <div className="flex items-center gap-2">
                              <span className="font-medium text-foreground">{c.name}</span>
                              {c.exchange && (
                                <span className="text-[10px] px-1.5 py-0.5 rounded bg-secondary text-muted-foreground">{c.exchange}</span>
                              )}
                            </div>
                            <span className="font-mono text-muted-foreground">{c.code}</span>
                          </button>
                        ))}
                      </div>
                    )}
                  </div>

                  {/* 快捷标的气泡 */}
                  <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
                    <span className="text-[11px] text-muted-foreground mr-0.5">
                      {template === "industry" ? "热门赛道：" : recentStocks.length > 0 ? "最近浏览 / 常用：" : "示例标的："}
                    </span>
                    {template === "industry"
                      ? HOT_INDUSTRIES.map((ind) => (
                          <button
                            key={ind}
                            type="button"
                            onClick={() => {
                              setTargetInput(ind);
                              setPickedTarget(null);
                              setError("");
                            }}
                            className={`rounded-md border px-2 py-0.5 text-[11px] transition-colors ${
                              targetInput.trim() === ind
                                ? "border-gold/50 bg-accent text-gold"
                                : "border-border/70 bg-secondary/40 text-muted-foreground hover:text-foreground"
                            }`}
                          >
                            {ind}
                          </button>
                        ))
                      : quickStocks.map((s) => {
                          const activeChip = pickedTarget?.code === s.code;
                          return (
                            <button
                              key={s.code}
                              type="button"
                              onClick={() => selectStockCandidate(s)}
                              className={`rounded-md border px-2 py-0.5 text-[11px] transition-colors ${
                                activeChip
                                  ? "border-gold/50 bg-accent text-gold"
                                  : "border-border/70 bg-secondary/40 text-muted-foreground hover:text-foreground"
                              }`}
                            >
                              {s.name} <span className="font-mono opacity-70">{s.code.split(".")[0]}</span>
                            </button>
                          );
                        })}
                  </div>
                </div>

                {/* 行业研究专属：直接指定要分析的具体股票（解决“只能分析领域、不能直接输股名查股分析”的痛点） */}
                {template === "industry" && (
                  <div className="space-y-2 pt-2 border-t border-border/60" ref={focusStockBoxRef}>
                    <label htmlFor="research-focus-stock-input" className="text-xs font-medium text-foreground/90 flex flex-wrap items-center gap-2">
                      <span>指定分析个股（直接输入股票名称 / 代码 / 拼音查找）</span>
                      <span className="text-[10.5px] font-normal text-muted-foreground">
                        · 填行业+个股将联动剖析；仅填股票名称将直接对该个股做完整深度分析
                      </span>
                    </label>

                    <div className="relative">
                      <div className="flex items-center gap-2 rounded-lg bg-input border border-border focus-within:border-gold/60 px-3 py-2 transition-colors">
                        <TrendingUp className="size-4 text-gold shrink-0" />
                        <input
                          id="research-focus-stock-input"
                          value={focusStockInput}
                          onChange={(e) => {
                            setFocusStockInput(e.target.value);
                            setPickedFocusStock(null);
                            if (error) setError("");
                          }}
                          onFocus={() => {
                            if (focusCandidates.length > 0) setFocusDropdownOpen(true);
                          }}
                          onKeyDown={(e) => {
                            if (isImeKeyEvent(e.nativeEvent)) return;
                            if (e.key === "Escape") {
                              setFocusDropdownOpen(false);
                              return;
                            }
                            if (focusCandidates.length && focusDropdownOpen && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
                              e.preventDefault();
                              const step = e.key === "ArrowDown" ? 1 : -1;
                              setFocusCandIdx((idx) => (idx < 0 ? (step === 1 ? 0 : focusCandidates.length - 1) : (idx + step + focusCandidates.length) % focusCandidates.length));
                              return;
                            }
                            if (e.key === "Enter") {
                              e.preventDefault();
                              if (focusDropdownOpen && focusCandidates[focusCandIdx]) {
                                selectFocusStockCandidate(focusCandidates[focusCandIdx]);
                                return;
                              }
                              void launchResearch({
                                rawTarget: targetInput,
                                tpl: template,
                                queryText: focusQuery,
                                focusStockRaw: pickedFocusStock ? pickedFocusStock.code : focusStockInput,
                                knownFocusStock: pickedFocusStock,
                              });
                            }
                          }}
                          placeholder="输入具体股票名称，如：寒武纪、贵州茅台、宁德时代、赛力斯 或 688256…"
                          className="w-full bg-transparent text-sm outline-none placeholder:text-muted-foreground"
                          spellCheck={false}
                        />
                        {searchingFocusStock && <Loader2 className="size-4 animate-spin text-muted-foreground shrink-0" />}
                        {pickedFocusStock && (
                          <span className="shrink-0 inline-flex items-center gap-1 rounded bg-gold/15 border border-gold/35 px-2 py-0.5 text-[11px] font-mono text-gold">
                            已锁定 {pickedFocusStock.code}
                            <button
                              type="button"
                              aria-label="清除指定个股"
                              onClick={() => {
                                setPickedFocusStock(null);
                                setFocusStockInput("");
                              }}
                              className="hover:text-foreground"
                            >
                              <X className="size-3" />
                            </button>
                          </span>
                        )}
                      </div>

                      {focusDropdownOpen && focusCandidates.length > 0 && (
                        <div className="absolute z-20 left-0 right-0 mt-1 rounded-xl border border-border bg-popover shadow-lg overflow-hidden">
                          {focusCandidates.map((c, index) => (
                            <button
                              key={c.code}
                              type="button"
                              onClick={() => selectFocusStockCandidate(c)}
                              className={"w-full flex items-center justify-between px-3.5 py-2 text-xs hover:bg-accent transition-colors text-left " + (index === focusCandIdx ? "bg-accent" : "")}
                            >
                              <div className="flex items-center gap-2">
                                <span className="font-medium text-foreground">{c.name}</span>
                                {c.exchange && (
                                  <span className="text-[10px] px-1.5 py-0.5 rounded bg-secondary text-muted-foreground">{c.exchange}</span>
                                )}
                              </div>
                              <span className="font-mono text-muted-foreground">{c.code}</span>
                            </button>
                          ))}
                        </div>
                      )}
                    </div>

                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="text-[11px] text-muted-foreground mr-0.5">
                        {recentStocks.length > 0 ? "快速选股：" : "常用个股："}
                      </span>
                      {quickStocks.map((s) => {
                        const activeChip = pickedFocusStock?.code === s.code;
                        return (
                          <button
                            key={s.code}
                            type="button"
                            onClick={() => selectFocusStockCandidate(s)}
                            className={`rounded-md border px-2 py-0.5 text-[11px] transition-colors ${
                              activeChip
                                ? "border-gold/50 bg-accent text-gold"
                                : "border-border/70 bg-secondary/40 text-muted-foreground hover:text-foreground"
                            }`}
                          >
                            {s.name} <span className="font-mono opacity-70">{s.code.split(".")[0]}</span>
                          </button>
                        );
                      })}
                    </div>
                  </div>
                )}

                {/* 第三步：可选研究关注点（打通后端 query） */}
                <div className="space-y-2 pt-2 border-t border-border/60">
                  <label htmlFor="research-focus-input" className="text-xs font-medium text-foreground/90 flex items-center gap-2">
                    <span className="inline-grid place-items-center size-4.5 rounded-full bg-secondary text-muted-foreground text-[10px] font-mono">3</span>
                    特别关注的研究问题
                    <span className="text-[10.5px] font-normal text-muted-foreground">（可选 · AI 会在撰写各章节时重点回应）</span>
                  </label>

                  <input
                    id="research-focus-input"
                    value={focusQuery}
                    onChange={(e) => setFocusQuery(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" && !isImeKeyEvent(e.nativeEvent)) {
                        e.preventDefault();
                        void launchResearch({
                          rawTarget: pickedTarget ? pickedTarget.code : targetInput,
                          tpl: template,
                          queryText: focusQuery,
                          known: pickedTarget,
                          focusStockRaw: pickedFocusStock ? pickedFocusStock.code : focusStockInput,
                          knownFocusStock: pickedFocusStock,
                        });
                      }
                    }}
                    placeholder="例如：重点分析海外收入增速、毛利率拐点、自由现金流或分红可持续性…"
                    className="w-full rounded-lg bg-input border border-border focus:border-gold/60 px-3 py-2 text-xs outline-none placeholder:text-muted-foreground transition-colors"
                  />

                  <div className="flex flex-wrap gap-1.5">
                    {FOCUS_PRESETS[template].map((preset) => (
                      <button
                        key={preset}
                        type="button"
                        onClick={() => setFocusQuery((cur) => (cur === preset ? "" : preset))}
                        className={`rounded-md border px-2 py-0.5 text-[10.5px] transition-colors ${
                          focusQuery === preset
                            ? "border-gold/50 bg-accent text-gold"
                            : "border-transparent bg-secondary/40 text-muted-foreground hover:text-foreground"
                        }`}
                      >
                        + {preset}
                      </button>
                    ))}
                  </div>
                </div>

                {/* 启动主按钮 */}
                <div className="pt-2 flex flex-wrap items-center justify-between gap-3">
                  <div className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
                    <Clock3 className="size-3.5 text-gold shrink-0" />
                    <span>预计 25–60 秒完成多源取数与逐章流式撰写，后台切页不中断</span>
                  </div>

                  <motion.button
                    whileTap={{ scale: 0.985 }}
                    type="button"
                    disabled={
                      submitting
                      || (template === "industry"
                        ? !targetInput.trim() && !focusStockInput.trim() && !pickedFocusStock
                        : template !== "market_recap" && !targetInput.trim() && !pickedTarget)
                    }
                    onClick={() =>
                      void launchResearch({
                        rawTarget: pickedTarget ? pickedTarget.code : targetInput,
                        tpl: template,
                        queryText: focusQuery,
                        known: pickedTarget,
                        focusStockRaw: pickedFocusStock ? pickedFocusStock.code : focusStockInput,
                        knownFocusStock: pickedFocusStock,
                      })
                    }
                    className="flex items-center gap-2 rounded-lg bg-gold px-5 py-2.5 text-sm font-medium text-gold-foreground hover:brightness-110 disabled:opacity-45 disabled:cursor-not-allowed transition-all shadow-sm"
                  >
                    {submitting ? (
                      <>
                        <Loader2 className="size-4 animate-spin" /> 正在核验标的并启动…
                      </>
                    ) : (
                      <>
                        <Play className="size-4 fill-current" />{" "}
                        {template === "industry" && (pickedFocusStock || focusStockInput.trim())
                          ? targetInput.trim()
                            ? "立即启动行业 + 个股联动研究"
                            : "立即启动个股深度研究"
                          : `立即启动${templateLabel(template)}研究`}
                        <ArrowRight className="size-4" />
                      </>
                    )}
                  </motion.button>
                </div>
              </div>
            </div>
          )}
        </div>
      </section>
    </div>
  );
}
