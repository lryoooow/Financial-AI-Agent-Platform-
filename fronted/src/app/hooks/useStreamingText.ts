import { useEffect, useRef, useState } from "react";

const segmenter = new Intl.Segmenter("zh", { granularity: "grapheme" });

function toSegments(s: string): string[] {
  return s ? Array.from(segmenter.segment(s), ({ segment }) => segment) : [];
}

function prefersReducedMotion(): boolean {
  return typeof window !== "undefined" && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

export interface StreamingTextOptions {
  /** 是否从 0 字开始平滑流式展开（用于顺序流式研报中挂载时已有预缓冲文本的章节，避免整段闪现）。 */
  startFromZero?: boolean;
  /** 源文本是否已经全部到达（如该章节已收到收口事件或整份报告已 done）。 */
  sourceComplete?: boolean;
  /** 当 sourceComplete 为 true 且视觉上已平滑吐完最后一个字符时触发一次（用于解锁下一块内容）。 */
  onComplete?: () => void;
}

/**
 * 单常驻 rAF 消费循环的平滑流式文本钩子：
 * 1. 新 token 到达仅向 ref 增量追加切片，绝不 cancelAnimationFrame，彻底消除快模型下 rAF 饥饿；
 * 2. 基于真实帧间隔 dt 的恒定可读流速（~200-360 字/秒），快模型爆发也不闪现；
 * 3. 支持 startFromZero + sourceComplete + onComplete，驱动整篇报告严格自上而下顺序流式产出；
 * 4. 历史归档/非流式内容或 prefers-reduced-motion 下零延迟直出。
 */
export function useStreamingText(
  text: string,
  streaming: boolean,
  options?: StreamingTextOptions,
) {
  const startFromZero = Boolean(options?.startFromZero);
  const sourceComplete = options?.sourceComplete ?? !streaming;
  const initEmpty = startFromZero && streaming && !prefersReducedMotion();

  const [visible, setVisible] = useState(() => (initEmpty ? "" : text));
  const segsRef = useRef<{ text: string; segs: string[] }>(
    initEmpty ? { text: "", segs: [] } : { text, segs: toSegments(text) },
  );
  const shownCountRef = useRef<number>(initEmpty ? 0 : segsRef.current.segs.length);
  const shownTextRef = useRef<string>(initEmpty ? "" : text);
  const streamingRef = useRef<boolean>(streaming);
  const sourceCompleteRef = useRef<boolean>(sourceComplete);
  const onCompleteRef = useRef<(() => void) | undefined>(options?.onComplete);
  const completedSentRef = useRef<boolean>(false);
  const drainingRef = useRef<boolean>(initEmpty);
  const rafRef = useRef<number>(0);
  const lastTickRef = useRef<number>(0);

  streamingRef.current = streaming;
  sourceCompleteRef.current = sourceComplete;
  onCompleteRef.current = options?.onComplete;

  useEffect(() => {
    if (!sourceComplete) {
      completedSentRef.current = false;
    }

    const notifyDoneIfReady = () => {
      if (sourceCompleteRef.current && !completedSentRef.current) {
        completedSentRef.current = true;
        onCompleteRef.current?.();
      }
    };

    const stopLoop = () => {
      if (rafRef.current) {
        cancelAnimationFrame(rafRef.current);
        rafRef.current = 0;
      }
      lastTickRef.current = 0;
    };

    const snap = (next: string) => {
      stopLoop();
      const segs = toSegments(next);
      segsRef.current = { text: next, segs };
      shownCountRef.current = segs.length;
      shownTextRef.current = next;
      drainingRef.current = false;
      setVisible(next);
      notifyDoneIfReady();
    };

    if (prefersReducedMotion()) {
      snap(text);
      return;
    }

    const prevShown = shownTextRef.current;
    const prevShownTrim = prevShown.trimEnd();
    const nextTrim = text.trimEnd();
    const isIncremental =
      prevShown.length === 0 ||
      text.startsWith(prevShown) ||
      (prevShownTrim.length > 0 && nextTrim.startsWith(prevShownTrim) && nextTrim.length >= prevShownTrim.length);

    if (!streaming) {
      if (drainingRef.current && isIncremental && nextTrim.length > prevShownTrim.length) {
        const cur = segsRef.current;
        if (text.startsWith(cur.text)) {
          const delta = text.slice(cur.text.length);
          segsRef.current = {
            text,
            segs: delta ? [...cur.segs, ...toSegments(delta)] : cur.segs,
          };
        } else {
          const segs = toSegments(text);
          segsRef.current = { text, segs };
          shownCountRef.current = Math.min(shownCountRef.current, segs.length);
          shownTextRef.current = segs.slice(0, shownCountRef.current).join("");
        }
      } else {
        snap(text);
        return;
      }
    } else {
      drainingRef.current = true;
      if (!isIncremental) {
        snap(text);
        drainingRef.current = !sourceComplete;
        return;
      }
      const cur = segsRef.current;
      if (text.startsWith(cur.text)) {
        const delta = text.slice(cur.text.length);
        if (delta) {
          segsRef.current = { text, segs: [...cur.segs, ...toSegments(delta)] };
        }
      } else {
        const segs = toSegments(text);
        segsRef.current = { text, segs };
        shownCountRef.current = Math.min(shownCountRef.current, segs.length);
        shownTextRef.current = segs.slice(0, shownCountRef.current).join("");
      }
    }

    if (shownCountRef.current >= segsRef.current.segs.length) {
      if (shownTextRef.current !== segsRef.current.text) {
        shownTextRef.current = segsRef.current.text;
        setVisible(shownTextRef.current);
      }
      if (!streaming || sourceComplete) {
        drainingRef.current = false;
        stopLoop();
        notifyDoneIfReady();
      }
      return;
    }

    if (rafRef.current) return;

    const tick = (now: number) => {
      rafRef.current = 0;
      const dt = lastTickRef.current ? Math.min(50, Math.max(4, now - lastTickRef.current)) : 16;
      lastTickRef.current = now;
      const { segs, text: targetText } = segsRef.current;
      const total = segs.length;
      const remaining = total - shownCountRef.current;
      if (remaining <= 0) {
        lastTickRef.current = 0;
        if (!streamingRef.current || sourceCompleteRef.current) {
          drainingRef.current = false;
        }
        if (shownTextRef.current !== targetText) {
          shownTextRef.current = targetText;
          setVisible(targetText);
        }
        notifyDoneIfReady();
        return;
      }
      // 恒定可读的流式吐字速度（~200-360 字/秒），既不拖沓也不因快模型突发而整段闪现
      const charsPerSec = remaining > 420 ? 360 : remaining > 200 ? 270 : 210;
      const step = Math.min(remaining, Math.max(1, Math.round((charsPerSec * dt) / 1000)));
      const prevCount = shownCountRef.current;
      const nextCount = prevCount + step;
      shownCountRef.current = nextCount;
      shownTextRef.current =
        nextCount >= total
          ? targetText
          : shownTextRef.current + segs.slice(prevCount, nextCount).join("");
      setVisible(shownTextRef.current);
      if (nextCount < total) {
        rafRef.current = requestAnimationFrame(tick);
      } else {
        lastTickRef.current = 0;
        if (!streamingRef.current || sourceCompleteRef.current) {
          drainingRef.current = false;
        }
        notifyDoneIfReady();
      }
    };

    rafRef.current = requestAnimationFrame(tick);
  }, [streaming, text, sourceComplete]);

  useEffect(() => {
    return () => {
      if (rafRef.current) {
        cancelAnimationFrame(rafRef.current);
        rafRef.current = 0;
      }
    };
  }, []);

  return streaming || drainingRef.current ? visible : text;
}
