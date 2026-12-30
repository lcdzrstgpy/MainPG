import { useCallback, useEffect, useRef, useState, type CSSProperties, type PointerEvent as ReactPointerEvent } from "react";
import { createPortal } from "react-dom";
import {
  fetchSensitiveWords,
  parseSensitiveWordsInput,
  saveSensitiveWords,
} from "../../../shared/api/sensitiveWords";
import {
  fetchWeightFilter,
  formatWeightGrams,
  saveWeightFilter,
} from "../../../shared/api/weightFilter";

export type CollectionGateMode = "daily" | "shop" | "plugin";

type Slide = { src: string };

/**
 * 三个入口圆泡的背景素材：定向=合规商品图；整店/插件=脱敏后的平台页截图
 * （店名与供应商已模糊）。与原来入口卡的素材保持一致。
 */
const SLIDES: Record<CollectionGateMode, Slide[]> = {
  daily: [
    { src: "/assets/daily-selection/desk.jpg" },
    { src: "/assets/daily-selection/pet.jpg" },
    { src: "/assets/daily-selection/case.jpg" },
    { src: "/assets/daily-selection/garden.jpg" },
  ],
  shop: [
    { src: "/assets/daily-selection/store-1.jpg" },
    { src: "/assets/daily-selection/store-2.jpg" },
  ],
  plugin: [
    { src: "/assets/daily-selection/search-1.jpg" },
    { src: "/assets/daily-selection/search-2.jpg" },
  ],
};

type GateEntry = {
  mode: CollectionGateMode;
  label: string;
  iconClass: string;
  tagline: string;
  intro: string;
  bullets: string[];
  slides: Slide[];
};

const ENTRIES: GateEntry[] = [
  {
    mode: "daily",
    label: "定向采集",
    iconClass: "icon-search",
    tagline: "关键词 / 参考图",
    intro: "给一个明确方向，系统逐条拉取商品详情，适合已有目标款、想横向比价。",
    bullets: [
      "输入最多 5 个关键词，或提供一张参考图",
      "逐条抓取 SKU、阶梯价、属性与库存",
      "按综合分排序后确认入池",
    ],
    slides: SLIDES.daily,
  },
  {
    mode: "shop",
    label: "整店采集",
    iconClass: "icon-shop",
    tagline: "整店链接 · 批量筛款",
    intro: "把一个店铺整店扫一遍，按销量、价格、上新时间批量筛出可做的款。",
    bullets: [
      "粘贴 1688 店铺链接即可开跑",
      "先粗筛再逐款补详情，省调用量",
      "结果按批次归档，可回看与续采",
    ],
    slides: SLIDES.shop,
  },
  {
    mode: "plugin",
    label: "插件采集",
    iconClass: "icon-cloud",
    tagline: "浏览器插件 · 一键收录",
    intro: "在 1688 / 淘宝页面上用浏览器插件点一下，把当前商品直接收进工作台。",
    bullets: [
      "适合边逛边收，不离开原页面",
      "自动带回落地的价格与规格",
      "收录后可继续补图与核价",
    ],
    slides: SLIDES.plugin,
  },
];

/** 拖影粒子上限与生成间隔：低配机器上宁可少而稳。 */
const MAX_PARTICLES = 26;
const EMIT_INTERVAL_MS = 30;
const PARTICLE_LIFE_MS = 620;

type Particle = {
  x: number;
  y: number;
  vx: number;
  vy: number;
  bornAt: number;
  size: number;
};

type Props = {
  onEnter: (mode: CollectionGateMode) => void;
};

/**
 * 采集入口独立界面。
 *
 * 交互（2026-11-05 第二版）：
 *  1. 三个圆泡按韦恩图交错排布（上、左下、右下，尺寸与高度刻意不等），悬停放大、其余后退；
 *  2. 科技感：网格底纹、扫描线、角标、渐变描边环，但全部是「合成层」动画；
 *  3. 性能：光粒拖影改成单张 canvas（粒子有上限、空闲即停 rAF），
 *     柔光跟随改用 transform，弹层不做 backdrop-filter；
 *     系统「流畅模式」（html[data-perf-mode="on"]）下直接关掉 canvas、气泡与扫描线。
 */
export function CollectionEntryGate({ onEnter }: Props) {
  const stageRef = useRef<HTMLDivElement | null>(null);
  const glowRef = useRef<HTMLSpanElement | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const particlesRef = useRef<Particle[]>([]);
  const rafRef = useRef(0);
  const lastEmitRef = useRef(0);
  const spriteRef = useRef<HTMLCanvasElement | null>(null);
  const [hovered, setHovered] = useState<CollectionGateMode | null>(null);
  const motionOkay = useMotionAllowed();

  // 敏感词库：用户自行维护，采集过滤与草稿池一键剔除共用同一份。
  const [sensitiveOpen, setSensitiveOpen] = useState(false);
  const [sensitiveWords, setSensitiveWords] = useState<string[]>([]);
  const [sensitiveDraft, setSensitiveDraft] = useState("");
  const [sensitiveLoading, setSensitiveLoading] = useState(false);
  const [sensitiveSaving, setSensitiveSaving] = useState(false);
  const [sensitiveError, setSensitiveError] = useState("");
  const [sensitiveSaved, setSensitiveSaved] = useState(false);

  // 重量筛选：全局重量上限，采集时超重商品剔除；无准确重量的商品保留且不显示标签。
  const [weightOpen, setWeightOpen] = useState(false);
  const [weightEnabled, setWeightEnabled] = useState(false);
  const [weightLimitText, setWeightLimitText] = useState("");
  const [weightUnit, setWeightUnit] = useState<"g" | "kg">("g");
  const [weightLoading, setWeightLoading] = useState(false);
  const [weightSaving, setWeightSaving] = useState(false);
  const [weightError, setWeightError] = useState("");
  const [weightSaved, setWeightSaved] = useState(false);
  const [weightSetting, setWeightSetting] = useState<{ enabled: boolean; max_grams: number | null }>({
    enabled: false,
    max_grams: null,
  });

  useEffect(() => {
    let cancelled = false;
    fetchSensitiveWords()
      .then((res) => {
        if (!cancelled) setSensitiveWords(Array.isArray(res.words) ? res.words : []);
      })
      .catch(() => {
        /* 读取失败不阻塞采集入口，打开弹窗时会重新拉取 */
      });
    fetchWeightFilter()
      .then((res) => {
        if (cancelled) return;
        setWeightSetting({
          enabled: Boolean(res.enabled) && res.max_grams != null,
          max_grams: res.max_grams ?? null,
        });
      })
      .catch(() => {
        /* 读取失败不阻塞采集入口，打开弹窗时会重新拉取 */
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const openSensitiveDialog = useCallback(async () => {
    setSensitiveOpen(true);
    setSensitiveError("");
    setSensitiveSaved(false);
    setSensitiveLoading(true);
    try {
      const res = await fetchSensitiveWords();
      const words = Array.isArray(res.words) ? res.words : [];
      setSensitiveWords(words);
      setSensitiveDraft(words.join("\n"));
    } catch {
      setSensitiveDraft((current) => current || sensitiveWords.join("\n"));
      setSensitiveError("敏感词库读取失败，可稍后重试");
    } finally {
      setSensitiveLoading(false);
    }
  }, [sensitiveWords]);

  const closeSensitiveDialog = useCallback(() => {
    if (sensitiveSaving) return;
    setSensitiveOpen(false);
  }, [sensitiveSaving]);

  const handleSaveSensitiveWords = useCallback(async () => {
    const words = parseSensitiveWordsInput(sensitiveDraft);
    setSensitiveSaving(true);
    setSensitiveError("");
    setSensitiveSaved(false);
    try {
      const res = await saveSensitiveWords(words);
      const saved = Array.isArray(res.words) ? res.words : words;
      setSensitiveWords(saved);
      setSensitiveDraft(saved.join("\n"));
      setSensitiveSaved(true);
    } catch (err) {
      setSensitiveError(err instanceof Error ? err.message : "敏感词库保存失败，请稍后重试");
    } finally {
      setSensitiveSaving(false);
    }
  }, [sensitiveDraft]);

  const openWeightDialog = useCallback(async () => {
    setWeightOpen(true);
    setWeightError("");
    setWeightSaved(false);
    setWeightLoading(true);
    try {
      const res = await fetchWeightFilter();
      const enabled = Boolean(res.enabled) && res.max_grams != null;
      setWeightEnabled(enabled);
      setWeightSetting({ enabled, max_grams: res.max_grams ?? null });
      if (res.max_grams != null && res.max_grams >= 1000) {
        setWeightUnit("kg");
        setWeightLimitText(String(Number((res.max_grams / 1000).toFixed(3))));
      } else {
        setWeightUnit("g");
        setWeightLimitText(res.max_grams != null ? String(Number(res.max_grams.toFixed(1))) : "");
      }
    } catch {
      setWeightError("重量筛选设置读取失败，可稍后重试");
    } finally {
      setWeightLoading(false);
    }
  }, []);

  const closeWeightDialog = useCallback(() => {
    if (weightSaving) return;
    setWeightOpen(false);
  }, [weightSaving]);

  const handleSaveWeightFilter = useCallback(async () => {
    const trimmed = weightLimitText.trim();
    let grams: number | null = null;
    if (trimmed !== "") {
      const value = Number(trimmed);
      if (!Number.isFinite(value) || value <= 0) {
        setWeightError("请输入大于 0 的重量上限");
        setWeightSaved(false);
        return;
      }
      grams = weightUnit === "kg" ? value * 1000 : value;
    }
    if (weightEnabled && grams == null) {
      setWeightError("启用重量筛选前请先填写重量上限");
      setWeightSaved(false);
      return;
    }
    setWeightSaving(true);
    setWeightError("");
    setWeightSaved(false);
    try {
      const res = await saveWeightFilter({ enabled: weightEnabled, max_grams: grams });
      const enabled = Boolean(res.enabled) && res.max_grams != null;
      setWeightSetting({ enabled, max_grams: res.max_grams ?? null });
      setWeightEnabled(enabled);
      setWeightSaved(true);
    } catch (err) {
      setWeightError(err instanceof Error ? err.message : "重量筛选设置保存失败，请稍后重试");
    } finally {
      setWeightSaving(false);
    }
  }, [weightLimitText, weightUnit, weightEnabled]);

  useEffect(() => {
    if (!sensitiveOpen && !weightOpen) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      if (sensitiveOpen && !sensitiveSaving) setSensitiveOpen(false);
      if (weightOpen && !weightSaving) setWeightOpen(false);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [sensitiveOpen, sensitiveSaving, weightOpen, weightSaving]);

  const draw = useCallback(() => {
    const canvas = canvasRef.current;
    const ctx = canvas?.getContext("2d");
    if (!canvas || !ctx) return;
    const dpr = Math.min(window.devicePixelRatio || 1, 1.5);
    const now = performance.now();
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    const sprite = spriteRef.current;
    const alive: Particle[] = [];
    for (const particle of particlesRef.current) {
      const age = now - particle.bornAt;
      if (age >= PARTICLE_LIFE_MS) continue;
      const progress = age / PARTICLE_LIFE_MS;
      const alpha = (1 - progress) * 0.85;
      const size = particle.size * (1 - progress * 0.55);
      const x = particle.x + particle.vx * progress;
      const y = particle.y + particle.vy * progress;
      if (sprite) {
        ctx.globalAlpha = alpha;
        ctx.drawImage(sprite, (x - size / 2) * dpr, (y - size / 2) * dpr, size * dpr, size * dpr);
      }
      alive.push(particle);
    }
    ctx.globalAlpha = 1;
    particlesRef.current = alive;
    if (alive.length > 0) {
      rafRef.current = window.requestAnimationFrame(draw);
    } else {
      rafRef.current = 0;
    }
  }, []);

  const startLoop = useCallback(() => {
    if (rafRef.current) return;
    rafRef.current = window.requestAnimationFrame(draw);
  }, [draw]);

  // 预渲染一枚光点精灵，避免每帧创建渐变对象（低配机器上开销明显）。
  useEffect(() => {
    const sprite = document.createElement("canvas");
    const size = 32;
    sprite.width = size;
    sprite.height = size;
    const ctx = sprite.getContext("2d");
    if (ctx) {
      const gradient = ctx.createRadialGradient(size / 2, size / 2, 0, size / 2, size / 2, size / 2);
      gradient.addColorStop(0, "rgba(255,255,255,.95)");
      gradient.addColorStop(0.45, "rgba(120,206,236,.55)");
      gradient.addColorStop(1, "rgba(120,206,236,0)");
      ctx.fillStyle = gradient;
      ctx.fillRect(0, 0, size, size);
    }
    spriteRef.current = sprite;
  }, []);

  // 画布尺寸跟随容器；DPR 封顶 1.5，4K 屏上也不至于让填充率翻倍。
  useEffect(() => {
    const stage = stageRef.current;
    const canvas = canvasRef.current;
    if (!stage || !canvas) return;
    const resize = () => {
      const rect = stage.getBoundingClientRect();
      const dpr = Math.min(window.devicePixelRatio || 1, 1.5);
      canvas.width = Math.round(rect.width * dpr);
      canvas.height = Math.round(rect.height * dpr);
      canvas.style.width = `${rect.width}px`;
      canvas.style.height = `${rect.height}px`;
    };
    resize();
    const observer = new ResizeObserver(resize);
    observer.observe(stage);
    return () => observer.disconnect();
  }, []);

  // 页面不可见时停掉 rAF 并清空粒子，切回来重新开始，避免后台空转。
  useEffect(() => {
    const onVisibility = () => {
      if (document.hidden) {
        particlesRef.current = [];
        if (rafRef.current) {
          window.cancelAnimationFrame(rafRef.current);
          rafRef.current = 0;
        }
      }
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      document.removeEventListener("visibilitychange", onVisibility);
      if (rafRef.current) window.cancelAnimationFrame(rafRef.current);
    };
  }, []);

  const handlePointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    const stage = stageRef.current;
    if (!stage) return;
    const rect = stage.getBoundingClientRect();
    const x = event.clientX - rect.left;
    const y = event.clientY - rect.top;

    // 柔光只改 transform（合成层），不做 top/left 过渡，避免每帧重排。
    if (glowRef.current) {
      glowRef.current.style.transform = `translate3d(${x - 170}px, ${y - 170}px, 0)`;
    }
    if (!motionOkay) return;

    const now = performance.now();
    if (now - lastEmitRef.current < EMIT_INTERVAL_MS) return;
    lastEmitRef.current = now;
    if (particlesRef.current.length >= MAX_PARTICLES) return;
    particlesRef.current.push({
      x,
      y,
      vx: (Math.random() - 0.5) * 34,
      vy: -14 - Math.random() * 26,
      bornAt: now,
      size: 5 + Math.random() * 6,
    });
    startLoop();
  };

  return (
    <section
      className={`collection-gate${hovered ? " has-hover" : ""}${motionOkay ? "" : " is-calm"}`}
      aria-label="采集入口"
      ref={stageRef}
      onPointerMove={handlePointerMove}
    >
      <span className="collection-gate-grid" aria-hidden="true" />
      <span className="collection-gate-sky" aria-hidden="true" />
      <span className="collection-gate-scan" aria-hidden="true" />
      <span className="collection-gate-glow" aria-hidden="true" ref={glowRef} />
      <canvas className="collection-gate-canvas" aria-hidden="true" ref={canvasRef} />
      <span className="collection-gate-bubbles" aria-hidden="true">
        {Array.from({ length: 9 }, (_, index) => (
          <i key={index} style={{ "--bubble-index": index } as CSSProperties} />
        ))}
      </span>
      <span className="collection-gate-frame" aria-hidden="true">
        <i /><i /><i /><i />
      </span>

      {/* 装饰层：同心水波纹 + 底部波浪，把三球之外的留白填满，纯静态、零渲染成本 */}
      <svg className="collection-gate-ripple" viewBox="0 0 600 520" aria-hidden="true" focusable="false">
        <g fill="none" stroke="rgba(56, 169, 214, .075)" strokeWidth=".8">
          <circle cx="300" cy="248" r="236" strokeDasharray="1 12" />
          <circle cx="300" cy="248" r="214" strokeDasharray="2 18" opacity=".8" />
          <circle cx="300" cy="248" r="188" opacity=".5" />
          <circle cx="300" cy="248" r="150" strokeDasharray="1 9" opacity=".45" />
        </g>
        <g fill="none" stroke="rgba(25, 189, 163, .08)" strokeWidth=".8">
          <path d="M64 248a236 236 0 0 1 472 0" strokeDasharray="4 14" />
          <path d="M92 352a208 208 0 0 0 416 0" strokeDasharray="2 16" opacity=".7" />
        </g>
      </svg>

      <svg className="collection-gate-waves" viewBox="0 0 1200 150" preserveAspectRatio="none" aria-hidden="true" focusable="false">
        <path
          d="M0 86c86-34 172-34 258 0s172 34 258 0 172-34 258 0 172 34 258 0"
          fill="none"
          stroke="rgba(56, 169, 214, .13)"
          strokeWidth="1"
        />
        <path
          d="M0 108c96-26 192-26 288 0s192 26 288 0 192-26 288 0 192 26 288 0"
          fill="none"
          stroke="rgba(25, 189, 163, .11)"
          strokeWidth=".9"
        />
        <path
          d="M0 130c110-22 220-22 330 0s220 22 330 0 220-22 330 0"
          fill="none"
          stroke="rgba(244, 168, 186, .12)"
          strokeWidth=".8"
        />
      </svg>

      <span className="collection-gate-aside collection-gate-aside--left" aria-hidden="true">
        <b>STEP 01</b>
        <i />
        选择货源来源
      </span>
      <span className="collection-gate-aside collection-gate-aside--right" aria-hidden="true">
        <b>SAME RULES</b>
        <i />
        同一套筛选与评分
      </span>

      <header className="collection-gate-head">
        <span className="collection-gate-eyebrow">COLLECTION ENTRY · SYS.01</span>
        <h2>先选一个采集方式</h2>
        <p>三种入口共用同一套筛选、评分与入池规则，差别只在货从哪里来。</p>
        <span className="collection-gate-status">
          <i aria-hidden="true" />
          3 个模块在线
        </span>
      </header>

      <div className="collection-gate-orbits">
        {ENTRIES.map((entry, index) => (
          <button
            key={entry.mode}
            type="button"
            className={`collection-gate-orb collection-gate-orb--${index}`}
            data-mode={entry.mode}
            aria-label={`${entry.label}：${entry.tagline}，点击直接进入`}
            onPointerEnter={() => setHovered(entry.mode)}
            onPointerLeave={() => setHovered((current) => (current === entry.mode ? null : current))}
            onFocus={() => setHovered(entry.mode)}
            onBlur={() => setHovered((current) => (current === entry.mode ? null : current))}
            onClick={() => onEnter(entry.mode)}
          >
            <span className="collection-gate-orb-media" aria-hidden="true">
              {entry.slides.slice(0, 3).map((slide) => (
                <img key={slide.src} src={slide.src} alt="" loading="lazy" draggable={false} />
              ))}
            </span>
            <span className="collection-gate-orb-ring" aria-hidden="true" />
            <span className="collection-gate-orb-body">
              <span className={`iconfont ${entry.iconClass}`} aria-hidden="true" />
              <strong>{entry.label}</strong>
              <small className="collection-gate-orb-tagline">{entry.tagline}</small>
              {/* 原来弹层里的说明收到气泡里，点进来之前就能读完 */}
              <span className="collection-gate-orb-note">{entry.intro}</span>
              <span className="collection-gate-orb-enter" aria-hidden="true">
                点击进入 <i>→</i>
              </span>
            </span>
          </button>
        ))}
        <button
          type="button"
          className="collection-gate-orb collection-gate-orb--sensitive"
          data-mode="sensitive"
          aria-label={`敏感词库：${sensitiveWords.length > 0 ? `已设置 ${sensitiveWords.length} 个词` : "点击添加敏感词"}，点击管理`}
          onPointerEnter={() => setHovered(null)}
          onClick={openSensitiveDialog}
        >
          <span className="collection-gate-orb-ring" aria-hidden="true" />
          <span className="collection-gate-orb-body">
            <span className="iconfont icon-filter" aria-hidden="true" />
            <strong>敏感词库</strong>
            <small className="collection-gate-orb-tagline">
              {sensitiveWords.length > 0 ? `已设 ${sensitiveWords.length} 个词` : "点击设置"}
            </small>
          </span>
          {sensitiveWords.length > 0 ? (
            <span className="collection-gate-orb-badge" aria-hidden="true">
              {sensitiveWords.length > 99 ? "99+" : sensitiveWords.length}
            </span>
          ) : null}
        </button>
        <button
          type="button"
          className="collection-gate-orb collection-gate-orb--weight"
          data-mode="weight"
          aria-label={`重量筛选：${
            weightSetting.enabled && weightSetting.max_grams != null
              ? `上限 ${formatWeightGrams(weightSetting.max_grams)}`
              : "未启用"
          }，点击设置`}
          onPointerEnter={() => setHovered(null)}
          onClick={openWeightDialog}
        >
          <span className="collection-gate-orb-media" aria-hidden="true">
            <img src="/assets/daily-selection/weight-scale.svg" alt="" loading="lazy" draggable={false} />
          </span>
          <span className="collection-gate-orb-ring" aria-hidden="true" />
          <span className="collection-gate-orb-body">
            <span className="iconfont icon-filter" aria-hidden="true" />
            <strong>重量筛选</strong>
            <small className="collection-gate-orb-tagline">
              {weightSetting.enabled && weightSetting.max_grams != null
                ? `上限 ${formatWeightGrams(weightSetting.max_grams)}`
                : "未启用"}
            </small>
          </span>
        </button>
      </div>

      {weightOpen
        ? createPortal(
            <div
              className="sensitive-words-mask"
              role="presentation"
              onMouseDown={(event) => {
                if (event.target === event.currentTarget) closeWeightDialog();
              }}
            >
              <div
                className="sensitive-words-dialog weight-filter-dialog"
                role="dialog"
                aria-modal="true"
                aria-labelledby="weight-filter-title"
              >
                <header className="sensitive-words-head">
                  <div>
                    <span className="sensitive-words-eyebrow">WEIGHT FILTER · LIMIT</span>
                    <h3 id="weight-filter-title">重量筛选</h3>
                    <p>
                      采集商品若带有准确重量且超过上限，插件采集（整页）、整店采集与插件收录会自动跳过；没有准确重量的商品正常保留，且不显示重量标签。
                    </p>
                  </div>
                  <button
                    type="button"
                    className="sensitive-words-close"
                    aria-label="关闭重量筛选"
                    onClick={closeWeightDialog}
                    disabled={weightSaving}
                  >
                    <i className="iconfont icon-close" aria-hidden="true" />
                  </button>
                </header>
                <label className="weight-filter-toggle">
                  <input
                    type="checkbox"
                    checked={weightEnabled}
                    onChange={(event) => {
                      setWeightEnabled(event.target.checked);
                      setWeightSaved(false);
                    }}
                    disabled={weightSaving || weightLoading}
                  />
                  <span>启用重量上限筛选（最重重量超过上限即剔除）</span>
                </label>
                <div className="sensitive-words-field">
                  <span>重量上限阈值</span>
                  <div className="weight-filter-input-row">
                    <input
                      type="number"
                      min={0}
                      step="any"
                      inputMode="decimal"
                      value={weightLimitText}
                      onChange={(event) => {
                        setWeightLimitText(event.target.value);
                        setWeightSaved(false);
                      }}
                      placeholder="例如 500"
                      disabled={weightSaving || weightLoading}
                    />
                    <select
                      value={weightUnit}
                      onChange={(event) => {
                        setWeightUnit(event.target.value === "kg" ? "kg" : "g");
                        setWeightSaved(false);
                      }}
                      disabled={weightSaving || weightLoading}
                      aria-label="重量上限单位"
                    >
                      <option value="g">克 (g)</option>
                      <option value="kg">千克 (kg)</option>
                    </select>
                  </div>
                </div>
                <p className="weight-filter-hint">
                  商品存在多个变体重量时按最重重量判断；草稿池卡片仅对采集到准确重量的商品显示「重量」栏目标签。
                </p>
                {weightError ? <p className="sensitive-words-error">{weightError}</p> : null}
                {weightSaved ? (
                  <p className="sensitive-words-saved">
                    {weightEnabled && weightSetting.max_grams != null
                      ? `已保存，重量上限 ${formatWeightGrams(weightSetting.max_grams)}，立即生效`
                      : "已保存，重量筛选未启用"}
                  </p>
                ) : null}
                <footer className="sensitive-words-actions">
                  <span className="sensitive-words-count">
                    {weightSetting.enabled && weightSetting.max_grams != null
                      ? `当前上限 ${formatWeightGrams(weightSetting.max_grams)}`
                      : "当前未启用"}
                  </span>
                  <button
                    type="button"
                    className="sensitive-words-btn sensitive-words-btn--ghost"
                    onClick={closeWeightDialog}
                    disabled={weightSaving}
                  >
                    取消
                  </button>
                  <button
                    type="button"
                    className="sensitive-words-btn sensitive-words-btn--primary"
                    onClick={handleSaveWeightFilter}
                    disabled={weightSaving || weightLoading}
                  >
                    {weightSaving ? "保存中…" : "保存设置"}
                  </button>
                </footer>
              </div>
            </div>,
            document.body,
          )
        : null}

      {sensitiveOpen
        ? createPortal(
            <div
              className="sensitive-words-mask"
              role="presentation"
              onMouseDown={(event) => {
                if (event.target === event.currentTarget) closeSensitiveDialog();
              }}
            >
              <div
                className="sensitive-words-dialog"
                role="dialog"
                aria-modal="true"
                aria-labelledby="sensitive-words-title"
              >
                <header className="sensitive-words-head">
                  <div>
                    <span className="sensitive-words-eyebrow">SENSITIVE WORDS · FILTER</span>
                    <h3 id="sensitive-words-title">敏感词库</h3>
                    <p>
                      商品标题包含以下任意词语时：插件采集（整页）与整店采集会自动跳过；AI 处理草稿池可一键剔除命中的待处理商品。
                    </p>
                  </div>
                  <button
                    type="button"
                    className="sensitive-words-close"
                    aria-label="关闭敏感词库"
                    onClick={closeSensitiveDialog}
                    disabled={sensitiveSaving}
                  >
                    <i className="iconfont icon-close" aria-hidden="true" />
                  </button>
                </header>
                <label className="sensitive-words-field">
                  <span>每行一个词，也可用逗号、顿号分隔；匹配时不区分大小写</span>
                  <textarea
                    value={sensitiveDraft}
                    onChange={(event) => {
                      setSensitiveDraft(event.target.value);
                      setSensitiveSaved(false);
                    }}
                    placeholder={"光\n电\nDIY\n定制"}
                    rows={7}
                    spellCheck={false}
                    disabled={sensitiveSaving || sensitiveLoading}
                  />
                </label>
                {sensitiveError ? <p className="sensitive-words-error">{sensitiveError}</p> : null}
                {sensitiveSaved ? (
                  <p className="sensitive-words-saved">已保存 {sensitiveWords.length} 个敏感词，立即生效</p>
                ) : null}
                <div className="sensitive-words-preview">
                  {sensitiveLoading ? (
                    <span className="sensitive-words-empty">正在读取敏感词库…</span>
                  ) : sensitiveWords.length > 0 ? (
                    <>
                      {sensitiveWords.slice(0, 30).map((word) => (
                        <span key={word} className="sensitive-words-chip">
                          {word}
                        </span>
                      ))}
                      {sensitiveWords.length > 30 ? (
                        <span className="sensitive-words-chip">+{sensitiveWords.length - 30}</span>
                      ) : null}
                    </>
                  ) : (
                    <span className="sensitive-words-empty">还没有敏感词，填写后保存即可生效。</span>
                  )}
                </div>
                <footer className="sensitive-words-actions">
                  <span className="sensitive-words-count">当前 {sensitiveWords.length} 个词</span>
                  <button
                    type="button"
                    className="sensitive-words-btn sensitive-words-btn--ghost"
                    onClick={closeSensitiveDialog}
                    disabled={sensitiveSaving}
                  >
                    取消
                  </button>
                  <button
                    type="button"
                    className="sensitive-words-btn sensitive-words-btn--primary"
                    onClick={handleSaveSensitiveWords}
                    disabled={sensitiveSaving || sensitiveLoading}
                  >
                    {sensitiveSaving ? "保存中…" : "保存敏感词"}
                  </button>
                </footer>
              </div>
            </div>,
            document.body,
          )
        : null}
    </section>
  );
}

/**
 * 只在「系统没要求减少动效」且「没开流畅模式」时跑装饰动画。
 * 流畅模式是弱机自动开启的（见 usePerformanceMode），这里直接读 <html> 属性，
 * 避免为了一个开关把整页订阅进去。
 */
function useMotionAllowed(): boolean {
  const read = () => {
    if (typeof document === "undefined") return false;
    if (document.documentElement.dataset.perfMode === "on") return false;
    return !window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
  };
  const [allowed, setAllowed] = useState(read);
  useEffect(() => {
    const media = window.matchMedia?.("(prefers-reduced-motion: reduce)");
    const update = () => setAllowed(read());
    media?.addEventListener("change", update);
    const observer = new MutationObserver(update);
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ["data-perf-mode"] });
    return () => {
      media?.removeEventListener("change", update);
      observer.disconnect();
    };
  }, []);
  return allowed;
}
