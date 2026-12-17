  import { useEffect, useRef, useState } from "react";

import type { WorkspaceModuleId } from "../navigation/modules";
import type { ProfitActivityPrefill } from "../../modules/profit_activity/types/products";
import { useTheme, THEME_META, BUILTIN_THEME_IDS, type ThemeId, type ThemeListItemFromServer, fetchThemeList } from "../../shared/hooks/useTheme";
import { UI_MODE_META, useUiMode, type UiModeId } from "../../shared/hooks/useUiMode";
import { InboxBell } from "../../shared/components/InboxBell";
import { getAuthAccount } from "../../transport/http/client";
import { useActiveTasks } from "../../shared/hooks/useActiveTasks";
import { slidingIndicatorStyle, useSlidingIndicator } from "../../shared/hooks/useSlidingIndicator";
import { useFadePresence } from "../../shared/hooks/useFadePresence";

/** 与个人中心共享的头像存储键，右键头像与个人中心头像保持一致。 */
export const AVATAR_STORAGE_KEY = "jye_workspace_avatar";
/** 头像变化通知：保存后派发，供同页其它位置（如个人中心）实时同步。 */
export const AVATAR_CHANGED_EVENT = "jye_avatar_changed";

export type WorkspaceTab = {
  key: string;
  moduleId: WorkspaceModuleId;
  label: string;
  /**
   * 写入快照时该模块在注册表里的名字。
   * 模块改名后，`label`（可能被动态文案覆盖，如「处理·12项」）会留在旧值上；
   * 还原时拿它和当前注册表比对，就能判断「是模块改名了」还是「这本来就是动态标题」。
   */
  moduleLabel?: string;
  icon: string;
  iconClass?: string;
  directionId?: string;
  draftIds?: number[];
  premiumDraftIds?: number[];
  /** 本批次 SKU 总数：处理设置页「开始处理」前的规模确认用。 */
  draftSkuCount?: number;
  processingOptions?: unknown;
  taskRunId?: number;
  taskId?: number;
  /**
   * 本页签开工中的任务号：页面内点「开始处理」/重试失败项后由页面回调写入。
   * 刷新恢复时按任务详情页恢复（继续轮询心跳）；实时渲染不读这个字段。
   */
  activeTaskId?: number;
  dimensionBatchId?: string;
  dimensionItemId?: string;
  returnTaskId?: number;
  dimensionChangeSetId?: string;
  initialSetId?: string;
  profitPrefill?: ProfitActivityPrefill;
  /** AI 视频页签内的当前路径；刷新 / 切页签后据此回到同一页面。 */
  aiVideoPath?: string;
};

type TopNavigationProps = {
  sidebarPinned: boolean;
  activeKey: string;
  tabs: WorkspaceTab[];
  onToggleSidebar: () => void;
  onSelectTab: (key: string) => void;
  onCloseTab: (key: string) => void;
  onOpenPersonalCenter: () => void;
  onOpenGuide?: () => void;
  onSignOut: () => void;
};

export function TopNavigation({ sidebarPinned, activeKey, tabs, onToggleSidebar, onSelectTab, onCloseTab, onOpenPersonalCenter, onOpenGuide, onSignOut }: TopNavigationProps) {
  const [closingKeys, setClosingKeys] = useState<string[]>([]);
  const [topbarStuck, setTopbarStuck] = useState(false);
  const [themePanelOpen, setThemePanelOpen] = useState(false);
  const [themeStoreOpen, setThemeStoreOpen] = useState(false);
  const [storeThemes, setStoreThemes] = useState<ThemeListItemFromServer[]>([]);
  const [storeLoading, setStoreLoading] = useState(false);
  const [storeError, setStoreError] = useState<string | null>(null);
  const [storeActionError, setStoreActionError] = useState<string | null>(null);
  const topbarRef = useRef<HTMLElement>(null);
  const themeMenuRef = useRef<HTMLDivElement>(null);
  const userMenuRef = useRef<HTMLDivElement>(null);
  const { theme, setTheme, downloadedThemes, isDownloaded, downloadTheme } = useTheme();
  const { uiMode, setUiMode } = useUiMode();
  const activeTabSignature = tabs.map((tab) => tab.key).join("|");
  const tabIndicator = useSlidingIndicator<HTMLDivElement>(":scope > .page-tab.is-active", [activeKey, activeTabSignature]);
  // 全局处理中任务 + 刚完成的任务：都没了就不渲染「进度」按钮。
  const { items: activeTasks, justFinished, dismissFinished } = useActiveTasks();
  // 「成功」只算真成功的；partial_failure / failed / cancelled 归到失败数，
  // 顶部显示「失败 N」用琥珀色，绝不把部分失败说成成功。
  const successCount = justFinished.filter((task) => task.ok).length;
  const failedCount = justFinished.length - successCount;
  const hasRunning = activeTasks.length > 0;
  const [progressPanelOpen, setProgressPanelOpen] = useState(false);
  // 主题浮层 / 任务进度浮层：收起时先播完淡出再卸载
  const themePanelPresence = useFadePresence(themePanelOpen || themeStoreOpen);
  const progressPresence = useFadePresence(progressPanelOpen);
  // 个人中心浮层改成受控状态（原来是 <details>，关闭时浏览器立刻隐藏内容，播不了退场动画）
  const [userMenuOpen, setUserMenuOpen] = useState(false);
  const userMenuPresence = useFadePresence(userMenuOpen);
  const progressPanelRef = useRef<HTMLDivElement>(null);
  // 页签栏：单行横向滚动，溢出时给一个「全部页签」入口，不再堆成好几排。
  const lowerRowRef = useRef<HTMLDivElement>(null);
  const tabMenuRef = useRef<HTMLDivElement>(null);
  const [tabsOverflow, setTabsOverflow] = useState(false);
  const [tabMenuOpen, setTabMenuOpen] = useState(false);
  const tabStripNode = () => lowerRowRef.current?.querySelector<HTMLDivElement>(".tab-strip") ?? null;

  // 切页签/开关页签后，把当前页签滚进可视区，避免它被挤到看不见的位置。
  useEffect(() => {
    const strip = tabStripNode();
    const tab = strip?.querySelector<HTMLElement>(".page-tab.is-active");
    if (!strip || !tab) return;
    const tabRect = tab.getBoundingClientRect();
    const stripRect = strip.getBoundingClientRect();
    if (tabRect.left < stripRect.left + 8) {
      strip.scrollBy({ left: tabRect.left - stripRect.left - 8, behavior: "smooth" });
    } else if (tabRect.right > stripRect.right - 8) {
      strip.scrollBy({ left: tabRect.right - stripRect.right + 8, behavior: "smooth" });
    }
  }, [activeKey, activeTabSignature]);

  // 页签是否已经超出宽度：只有溢出时才显示「全部页签」按钮。
  useEffect(() => {
    const strip = tabStripNode();
    if (!strip) return;
    const measure = () => setTabsOverflow(strip.scrollWidth - strip.clientWidth > 4);
    measure();
    strip.addEventListener("scroll", measure, { passive: true });
    const observer = new ResizeObserver(measure);
    observer.observe(strip);
    return () => {
      strip.removeEventListener("scroll", measure);
      observer.disconnect();
    };
  }, [activeTabSignature]);

  // 鼠标滚轮上下滚也能横向翻页签（标签多时不用去够滚动条）。
  useEffect(() => {
    const strip = tabStripNode();
    if (!strip) return;
    const onWheel = (event: WheelEvent) => {
      if (Math.abs(event.deltaY) <= Math.abs(event.deltaX)) return;
      if (strip.scrollWidth <= strip.clientWidth) return;
      strip.scrollLeft += event.deltaY;
      event.preventDefault();
    };
    strip.addEventListener("wheel", onWheel, { passive: false });
    return () => strip.removeEventListener("wheel", onWheel);
  }, []);

  // 点外面 / Esc 关闭「全部页签」浮层。
  useEffect(() => {
    if (!tabMenuOpen) return;
    const onPointerDown = (event: PointerEvent) => {
      if (!tabMenuRef.current?.contains(event.target as Node)) setTabMenuOpen(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setTabMenuOpen(false);
    };
    window.addEventListener("pointerdown", onPointerDown);
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("pointerdown", onPointerDown);
      window.removeEventListener("keydown", onKey);
    };
  }, [tabMenuOpen]);

  // 点面板外部 / 按 Esc 关闭：和用户菜单一致的心智，别让浮层粘住。
  useEffect(() => {
    if (!progressPanelOpen) return;
    const onPointerDown = (event: MouseEvent) => {
      if (!progressPanelRef.current?.contains(event.target as Node)) setProgressPanelOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setProgressPanelOpen(false);
    };
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [progressPanelOpen]);

  // 任务面板里点某项 → 跳到对应页签。
  // 注意：产品处理的任务详情页签 moduleId 是 `product_processing_tasks`（草稿池才是
  // `product_processing`），只按 module 找会跳到草稿池而不是「处理设置与进度」，
  // 所以先用 key 里的任务号按 taskRunId 精确匹配。
  // 后端 module 名跟前端页签 moduleId 不是一套；combo/pod 各自有多个子页签。
  const TASK_MODULE_TABS: Record<string, string[]> = {
    product_processing: ["product_processing"],
    pod_customization: ["pod_customization", "pod_semi_customization", "pod_replica", "pod_fission"],
    combo_kit: ["combo_generate", "combo_history"],
  };
  const taskModuleIds = (module: string) => TASK_MODULE_TABS[module] ?? [module];

  const resolveTaskTab = (module: string, key: string) => {
    const taskId = module === "product_processing" ? Number(key.split(":")[1]) : Number.NaN;
    const exact = Number.isFinite(taskId)
      ? tabs.find((tab) => tab.taskRunId === taskId || tab.activeTaskId === taskId)
      : undefined;
    const fallback = tabs.find((tab) => taskModuleIds(module).includes(tab.moduleId));
    return exact ?? fallback;
  };

  const jumpToTaskModule = (module: string, key: string) => {
    const target = resolveTaskTab(module, key);
    setProgressPanelOpen(false);
    if (target) onSelectTab(target.key);
  };

  // 桌面风格（apple）下仅支持经典配色；其它主题在 apple 模式会被映射回 classic，
  // 为避免「勾选使用中但实际不生效」的误导，apple 模式下禁用非 classic 主题切换。
  const appleMode = uiMode === "apple";

  // 本地头像：仅用于本地展示，base64 存 localStorage。
  const AVATAR_KEY = AVATAR_STORAGE_KEY;
  const [avatarSrc, setAvatarSrc] = useState<string | null>(() => {
    try {
      return localStorage.getItem(AVATAR_KEY);
    } catch {
      return null;
    }
  });
  const account = getAuthAccount<{ username?: string }>() ?? {};
  const displayName = account.username?.trim() || "";
  const fileInputRef = useRef<HTMLInputElement>(null);
  // 头像大图预览。
  const [avatarPreviewOpen, setAvatarPreviewOpen] = useState(false);

  const openAvatarPicker = () => fileInputRef.current?.click();

  const openAvatarPreview = () => {
    if (avatarSrc) setAvatarPreviewOpen(true);
  };

  const handleAvatarFile = (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    event.target.value = ""; // 允许再次选择同一文件
    if (!file || !file.type.startsWith("image/")) return;
    const reader = new FileReader();
    reader.onload = () => {
      const result = typeof reader.result === "string" ? reader.result : null;
      if (!result) return;
      setAvatarSrc(result);
      try {
        localStorage.setItem(AVATAR_KEY, result);
      } catch {
        // 存储空间不足时仅保留内存中的头像用于本次显示。
      }
      // 通知同页其它位置（如个人中心）头像已更新。
      self.dispatchEvent(new Event(AVATAR_CHANGED_EVENT));
    };
    reader.readAsDataURL(file);
  };
  // 关闭动画延迟期间判活用的最新 activeKey 与在途 timer（卸载时清理）。
  const activeKeyRef = useRef(activeKey);
  useEffect(() => {
    activeKeyRef.current = activeKey;
  }, [activeKey]);
  const closingTimers = useRef(new Set<number>());
  useEffect(() => {
    const timers = closingTimers.current;
    return () => {
      timers.forEach((id) => window.clearTimeout(id));
      timers.clear();
    };
  }, []);

  useEffect(() => {
    if (!themePanelOpen && !themeStoreOpen) return;
    const onDocMouseDown = (event: MouseEvent) => {
      if (themeMenuRef.current && !themeMenuRef.current.contains(event.target as Node)) {
        setThemePanelOpen(false);
        setThemeStoreOpen(false);
      }
    };
    document.addEventListener("mousedown", onDocMouseDown);
    return () => document.removeEventListener("mousedown", onDocMouseDown);
  }, [themePanelOpen, themeStoreOpen]);

  // 点击外部收起个人中心：打开消息中心 / 主题风格等其它顶栏面板时也让位，避免两个弹层叠在一起。
  useEffect(() => {
    if (!userMenuOpen) return;
    const menu = userMenuRef.current;
    if (!menu) return;
    const onDocMouseDown = (event: MouseEvent) => {
      if (!menu.contains(event.target as Node)) setUserMenuOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setUserMenuOpen(false);
    };
    document.addEventListener("mousedown", onDocMouseDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onDocMouseDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [userMenuOpen]);

  const closeUserMenu = () => setUserMenuOpen(false);

  // 打开商店时从后端拉取可下载主题列表。
  useEffect(() => {
    if (!themeStoreOpen) return;
    setStoreLoading(true);
    setStoreError(null);
    setStoreActionError(null);
    fetchThemeList()
      .then((themes) => {
        setStoreThemes(themes);
      })
      .catch((err: unknown) => {
        setStoreError(err instanceof Error ? err.message : "加载失败");
      })
      .finally(() => {
        setStoreLoading(false);
      });
  }, [themeStoreOpen]);

  useEffect(() => {
    // 桌面工作区（≥801px）窗口本身不滚动：顶栏改成绝对定位钉在工作区原位，所有页签
    // 共用 .content-card 这一个滚动容器（见 global.css 桌面媒体查询 + WorkspaceShell
    // 的 scrollPositions）。只读 window.scrollY 会让「顶栏滚动收起」永远等不到触发
    // 条件（2026-10-22 实测：滚 .content-card 400px，window.scrollY 仍是 0），所以
    // 两种滚动源都接上，谁在用谁生效。窄窗口仍是 document 滚动。
    const updateStuckState = (event?: Event) => {
      const target = event?.target;
      const contentScrollTop =
        target instanceof HTMLElement && target.classList.contains("content-card")
          ? target.scrollTop
          : 0;
      const scrollTop = Math.max(window.scrollY, contentScrollTop);
      setTopbarStuck((stuck) => (stuck ? scrollTop > 8 : scrollTop > 36));
    };

    const content = document.querySelector<HTMLElement>(".content-card");

    window.addEventListener("scroll", updateStuckState, { passive: true });
    content?.addEventListener("scroll", updateStuckState, { passive: true });
    window.addEventListener("resize", updateStuckState);
    updateStuckState();

    return () => {
      window.removeEventListener("scroll", updateStuckState);
      content?.removeEventListener("scroll", updateStuckState);
      window.removeEventListener("resize", updateStuckState);
    };
  }, []);

  const closeTabWithEffect = (key: string) => {
    if (closingKeys.includes(key)) return;
    // 记录关闭发起时该标签是否已激活：发起时激活的标签属于正常关闭，
    // 只有「发起时未激活、动画期间被重新激活」才是用户反悔重开。
    const wasActiveAtClose = activeKeyRef.current === key;
    setClosingKeys((current) => [...current, key]);
    const timer = window.setTimeout(() => {
      closingTimers.current.delete(timer);
      setClosingKeys((current) => current.filter((item) => item !== key));
      // 180ms 动画期间该标签若被重新打开并激活（activeKey 又指向它），说明用户
      // 想保留，跳过删除——否则会误删刚重开的标签。
      if (!wasActiveAtClose && activeKeyRef.current === key) return;
      onCloseTab(key);
    }, 180);
    closingTimers.current.add(timer);
  };

  // 「全部关闭」保护名单：正在跑任务的模块整块跳过（后端 module 与页签 moduleId
  // 不是一一对应，宁可多留几个也不能关掉正在跑的那个），再加上工作台与当前页签。
  const runningModuleIds = new Set<string>();
  const runningTabKeys = new Set<string>();
  activeTasks.forEach((task) => {
    const exact = resolveTaskTab(task.module, task.key);
    if (exact) runningTabKeys.add(exact.key);
    taskModuleIds(task.module).forEach((moduleId) => runningModuleIds.add(moduleId));
  });
  const closableTabs = tabs.filter(
    (tab) =>
      tab.moduleId !== "dashboard" &&
      tab.key !== activeKey &&
      !runningTabKeys.has(tab.key) &&
      !runningModuleIds.has(tab.moduleId),
  );

  const closeAllTabs = () => {
    closableTabs.forEach((tab) => closeTabWithEffect(tab.key));
  };

  return (
    <header ref={topbarRef} className={`topbar-card is-pinned ${topbarStuck ? "is-stuck" : ""}`}>
      <span className="topbar-glass" aria-hidden="true" />
      <div className="topbar-main">
        <button
          className={`icon-button sidebar-pin-button ${sidebarPinned ? "is-active" : ""}`}
          onClick={onToggleSidebar}
          aria-label={sidebarPinned ? "取消固定侧边栏" : "固定展开侧边栏"}
          aria-pressed={sidebarPinned}
          title={sidebarPinned ? "取消固定侧边栏" : "固定展开侧边栏"}
        >
          {uiMode === "apple" ? <span className="iconfont icon-appstore" aria-hidden="true" /> : "☰"}
        </button>
        {uiMode === "apple" ? (
          <div className="mac-toolbar-title"><strong>{tabs.find((tab) => tab.key === activeKey)?.label}</strong><span>界野工作台</span></div>
        ) : (
          <div className="breadcrumb"><span>工作台</span><span>/</span><strong>{tabs.find((tab) => tab.key === activeKey)?.label}</strong></div>
        )}
        <div id="workspace-topbar-status" className="topbar-status-slot" />
        <div className="topbar-actions">
          <button
            type="button"
            className="icon-button guide-entry-button"
            onClick={onOpenGuide}
            title="新手引导"
            aria-label="新手引导"
          >
            <i className="iconfont icon-question-circle" aria-hidden="true" />
          </button>
          <div className="theme-quick-menu" ref={themeMenuRef}>
            <button
              type="button"
              className={`theme-quick-trigger ${themePanelOpen || themeStoreOpen ? "is-active" : ""}`}
              onClick={() => {
                if (themeStoreOpen) {
                  setThemeStoreOpen(false);
                  setThemePanelOpen(false);
                } else {
                  setThemePanelOpen((open) => !open);
                }
              }}
              aria-label={`主题风格（当前：${THEME_META[theme].label}）`}
              aria-expanded={themePanelOpen || themeStoreOpen}
              title="主题风格"
            >
              <span className="face-mouth" aria-hidden="true" />
            </button>
            {themePanelPresence.mounted && (
              <div
                className={`theme-quick-popover ui-popover ${themeStoreOpen ? "is-store" : ""}`}
                role="dialog"
                aria-label="主题风格"
                data-open={themePanelPresence.open ? "true" : "false"}
                aria-hidden={!themePanelPresence.open}
              >
                {themeStoreOpen ? (
                  <div className="theme-store">
                    <header className="theme-quick-header">
                      <button
                        type="button"
                        className="theme-store-back"
                        onClick={() => setThemeStoreOpen(false)}
                        aria-label="返回快捷面板"
                      >
                        ←
                      </button>
                      <strong>更多主题</strong>
                      <span aria-hidden="true" />
                    </header>
                    {storeActionError && !storeLoading && !storeError && (
                      <div className="theme-store-action-error" role="alert">{storeActionError}</div>
                    )}
                    {storeLoading ? (
                      <div className="theme-store-empty">加载中…</div>
                    ) : storeError ? (
                      <div className="theme-store-empty is-error">{storeError}</div>
                    ) : (
                      <div className="theme-store-grid">
                        {storeThemes.map((item) => {
                          const id = item.id as ThemeId;
                          const downloaded = isDownloaded(id);
                          const active = theme === id;
                          const disabled = appleMode && id !== "classic";
                          const meta = THEME_META[id] ?? { label: item.label, swatch: item.swatch };
                          return (
                            <div key={id} className={`theme-store-card ${active ? "is-active" : ""} ${disabled ? "is-disabled" : ""}`}>
                              <span className="theme-store-swatch" style={{ background: meta.swatch }} />
                              <span className="theme-store-name">{meta.label}</span>
                              <span className="theme-store-desc">{item.description}</span>
                              <button
                                type="button"
                                disabled={disabled}
                                className={`theme-store-action ${downloaded ? "is-use" : "is-download"}`}
                                onClick={async () => {
                                  if (disabled) return;
                                  // 无条件走 downloadTheme：内部对"未下载/版本落后/已是最新"分别处理，
                                  // 主题包改版后点「使用」即自动更新到新版本。
                                  try {
                                    await downloadTheme(id);
                                    setStoreActionError(null);
                                  } catch (err) {
                                    setStoreActionError(err instanceof Error ? err.message : "下载失败，请重试");
                                    return;
                                  }
                                  setTheme(id);
                                  setThemeStoreOpen(false);
                                  setThemePanelOpen(false);
                                }}
                              >
                                {active ? "使用中" : downloaded ? "使用" : "下载"}
                              </button>
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </div>
                ) : (
                  <>
                    <header className="theme-quick-header"><strong>主题风格</strong></header>
                    {appleMode && (
                      <div className="theme-locked-hint" role="status">桌面风格下仅支持经典配色</div>
                    )}
                    <div className="theme-quick-options">
                      {BUILTIN_THEME_IDS.map((id) => {
                        const disabled = appleMode && id !== "classic";
                        return (
                          <button
                            key={id}
                            type="button"
                            disabled={disabled}
                            className={`theme-option ${theme === id ? "is-active" : ""} ${disabled ? "is-disabled" : ""}`}
                            onClick={() => {
                              if (disabled) return;
                              setTheme(id);
                              setThemePanelOpen(false);
                            }}
                          >
                            <span className="theme-swatch" style={{ background: THEME_META[id].swatch }} />
                            <span className="theme-option-name">{THEME_META[id].label}</span>
                            {theme === id && <span className="theme-check">✓</span>}
                          </button>
                        );
                      })}
                      {downloadedThemes.map((item) => {
                        const disabled = appleMode && item.id !== "classic";
                        return (
                          <button
                            key={item.id}
                            type="button"
                            disabled={disabled}
                            className={`theme-option ${theme === item.id ? "is-active" : ""} ${disabled ? "is-disabled" : ""}`}
                            onClick={() => {
                              if (disabled) return;
                              setTheme(item.id);
                              setThemePanelOpen(false);
                            }}
                          >
                            <span className="theme-swatch" style={{ background: item.swatch }} />
                            <span className="theme-option-name">{item.label}</span>
                            {theme === item.id && <span className="theme-check">✓</span>}
                          </button>
                        );
                      })}
                    </div>
                    <div className="theme-quick-footer">
                      <button
                        type="button"
                        className="theme-more-button"
                        onClick={() => setThemeStoreOpen(true)}
                      >
                        更多主题
                      </button>
                    </div>
                  </>
                )}
              </div>
            )}
          </div>
          <InboxBell />
          <div className="user-menu" ref={userMenuRef} data-open={userMenuOpen ? "true" : "false"}>
            <button
              type="button"
              className={`user-menu-trigger ${avatarSrc ? "has-avatar" : ""}`}
              onClick={() => setUserMenuOpen((open) => !open)}
              aria-expanded={userMenuOpen}
              aria-haspopup="dialog"
              aria-label="个人中心"
            >
              {avatarSrc ? (
                <img className="avatar-img" src={avatarSrc} alt="本地用户头像" title="查看大图" onClick={openAvatarPreview} />
              ) : (
                <span className="avatar">{uiMode === "apple" ? "界" : "U"}</span>
              )}
              {displayName ? <span>{displayName}</span> : (!avatarSrc && <span>本地用户</span>)}
              <span className="caret">⌄</span>
            </button>
            {userMenuPresence.mounted && (
            <div
              className="user-popover ui-popover"
              role="dialog"
              aria-label="个人中心"
              data-open={userMenuPresence.open ? "true" : "false"}
              aria-hidden={!userMenuPresence.open}
            >
              <strong>个人中心</strong>
              <span>管理当前员工账号</span>
              <div className="user-menu-actions">
                <button className="user-menu-action" type="button" onClick={openAvatarPicker}>
                  <span className="iconfont icon-camera" aria-hidden="true" />
                  <span>{avatarSrc ? "更换头像" : "上传头像"}</span>
                </button>
                <button className="user-menu-action" type="button" onClick={() => { closeUserMenu(); onOpenPersonalCenter(); }}>
                  <span className="iconfont icon-edit" aria-hidden="true" />
                  <span>用户账号</span>
                </button>
              </div>
              <div className="ui-mode-switcher">
                <span className="ui-mode-switcher-label">界面布局</span>
                <div className="ui-mode-options">
                  {(Object.keys(UI_MODE_META) as UiModeId[]).map((id) => (
                    <button
                      key={id}
                      type="button"
                      className={`ui-mode-option ${uiMode === id ? "is-active" : ""}`}
                      onClick={() => setUiMode(id)}
                    >
                      <span className={`ui-mode-preview is-${id}`} aria-hidden="true"><i /><i /></span>
                      <span className="ui-mode-copy"><strong>{UI_MODE_META[id].label}</strong><small>{UI_MODE_META[id].description}</small></span>
                      {uiMode === id && <span className="ui-mode-check">✓</span>}
                    </button>
                  ))}
                </div>
              </div>
              <button className="user-menu-signout" type="button" onClick={() => { closeUserMenu(); onSignOut(); }}>退出登录</button>
            </div>
            )}
          </div>
          <input
            ref={fileInputRef}
            className="avatar-file-input"
            type="file"
            accept="image/*"
            onChange={handleAvatarFile}
            aria-hidden="true"
            tabIndex={-1}
          />
        </div>
      </div>
      <div className="topbar-lower-row" ref={lowerRowRef}>
        <div
          className="tab-strip"
          aria-label="内容页标签导航"
          ref={tabIndicator.containerRef}
          data-indicator-ready={tabIndicator.ready ? "true" : "false"}
        >
          {tabIndicator.rect && <span className="page-tab-thumb" style={slidingIndicatorStyle(tabIndicator.rect)} aria-hidden="true" />}
          {tabs.map((tab) => (
            <div key={tab.key} className={`page-tab ${activeKey === tab.key ? "is-active" : ""} ${closingKeys.includes(tab.key) ? "is-closing" : ""}`}>
              <button onClick={() => onSelectTab(tab.key)}><span className={tab.iconClass} aria-hidden="true">{tab.icon}</span> {tab.label}</button>
              {tab.moduleId !== "dashboard" && <button className="tab-close" onClick={() => closeTabWithEffect(tab.key)} aria-label={`关闭${tab.label}`}><span className="tab-close-icon" aria-hidden="true">×</span></button>}
            </div>
          ))}
        </div>
        {tabsOverflow && (
          <div className="tab-overflow" ref={tabMenuRef}>
            <button
              type="button"
              className={`tab-overflow-trigger ${tabMenuOpen ? "is-open" : ""}`}
              onClick={() => setTabMenuOpen((open) => !open)}
              aria-expanded={tabMenuOpen}
              aria-label={`全部页签（${tabs.length} 个）`}
              title="全部页签"
            >
              <span aria-hidden="true">⋯</span>
              <span className="tab-overflow-count">{tabs.length}</span>
            </button>
            <div className="tab-overflow-panel" role="dialog" aria-label="全部页签" data-open={tabMenuOpen ? "true" : "false"} aria-hidden={!tabMenuOpen}>
              <div className="tab-overflow-head">
                <strong>全部页签</strong>
                <div className="tab-overflow-head-actions">
                  <span>{tabs.length} 个</span>
                  <button
                    type="button"
                    className="tab-overflow-close-all"
                    onClick={closeAllTabs}
                    disabled={closableTabs.length === 0}
                    title={
                      closableTabs.length === 0
                        ? "没有可关闭的页签（当前页签与处理中的页签会保留）"
                        : `关闭 ${closableTabs.length} 个页签（当前页签与处理中的页签会保留）`
                    }
                  >
                    全部关闭
                  </button>
                </div>
              </div>
              <ul>
                {tabs.map((tab) => (
                  <li key={tab.key}>
                    <button
                      type="button"
                      className={`tab-overflow-item ${activeKey === tab.key ? "is-active" : ""}`}
                      onClick={() => {
                        onSelectTab(tab.key);
                        setTabMenuOpen(false);
                      }}
                    >
                      <span className={tab.iconClass} aria-hidden="true">{tab.icon}</span>
                      <span className="tab-overflow-label">{tab.label}</span>
                    </button>
                    {tab.moduleId !== "dashboard" && (
                      <button
                        type="button"
                        className="tab-overflow-close"
                        onClick={() => closeTabWithEffect(tab.key)}
                        aria-label={`关闭${tab.label}`}
                        title="关闭页签"
                      >
                        ×
                      </button>
                    )}
                  </li>
                ))}
              </ul>
            </div>
          </div>
        )}
        {(hasRunning || justFinished.length > 0) && (
          <div className="task-progress" ref={progressPanelRef}>
            <button
              className={`task-progress-trigger ${progressPanelOpen ? "is-open" : ""} ${
                hasRunning ? "" : successCount > 0 ? "is-done" : "is-warn"
              }`}
              type="button"
              onClick={() => setProgressPanelOpen((open) => !open)}
              aria-expanded={progressPanelOpen}
              aria-label={
                hasRunning
                  ? `处理中任务 ${activeTasks.length} 项${successCount > 0 ? `，已成功 ${successCount} 项` : ""}${failedCount > 0 ? `，失败 ${failedCount} 项` : ""}，点击查看进度`
                  : `最近结束 ${justFinished.length} 项（成功 ${successCount}，失败 ${failedCount}），点击查看`
              }
            >
              {hasRunning ? (
                <>
                  <span className="task-progress-ring" aria-hidden="true" />
                  <span className="task-progress-num">{activeTasks.length}</span>
                  <span className="task-progress-text">处理中</span>
                  {successCount > 0 && <span className="task-progress-extra">· 成功 {successCount}</span>}
                  {failedCount > 0 && <span className="task-progress-extra is-fail">· 失败 {failedCount}</span>}
                </>
              ) : successCount > 0 ? (
                <>
                  <span className="task-progress-check" aria-hidden="true">✓</span>
                  <span className="task-progress-num">{successCount}</span>
                  <span className="task-progress-text">成功</span>
                  {failedCount > 0 && <span className="task-progress-extra is-fail">· 失败 {failedCount}</span>}
                </>
              ) : (
                <>
                  <span className="task-progress-check is-fail" aria-hidden="true">!</span>
                  <span className="task-progress-num">{failedCount}</span>
                  <span className="task-progress-text">失败</span>
                </>
              )}
            </button>
            {progressPresence.mounted && (
              <div
                className="task-progress-panel ui-popover"
                role="dialog"
                aria-label="处理任务进度"
                data-open={progressPresence.open ? "true" : "false"}
                aria-hidden={!progressPresence.open}
              >
                <div className="task-progress-panel-head">
                  <strong>
                    {hasRunning ? `处理中 ${activeTasks.length} 项` : `最近结束 ${justFinished.length} 项`}
                    {successCount > 0 ? ` · 成功 ${successCount}` : ""}
                    {failedCount > 0 ? ` · 失败 ${failedCount}` : ""}
                  </strong>
                  <span>{hasRunning ? "点击可跳到对应页签" : "点 × 可清掉这条记录"}</span>
                </div>
                {activeTasks.length > 0 && (
                  <ul className="task-progress-list">
                    {activeTasks.map((task) => {
                      const hasTotal = typeof task.total === "number" && task.total > 0;
                      const done = hasTotal ? Math.min(task.done ?? 0, task.total as number) : 0;
                      const percent = hasTotal ? Math.round((done / (task.total as number)) * 100) : null;
                      return (
                        <li key={task.key}>
                          <button type="button" className="task-progress-item" onClick={() => jumpToTaskModule(task.module, task.key)}>
                            <span className="task-progress-item-top">
                              <span className="task-progress-module">{task.moduleLabel}</span>
                              <span className="task-progress-title">{task.title}</span>
                              <span className="task-progress-value">
                                {percent === null ? "进行中" : `${done}/${task.total}`}
                              </span>
                            </span>
                            <span className={`task-progress-bar ${percent === null ? "is-indeterminate" : ""}`} aria-hidden="true">
                              <span style={percent === null ? undefined : { width: `${percent}%` }} />
                            </span>
                          </button>
                        </li>
                      );
                    })}
                  </ul>
                )}
                {justFinished.length > 0 && (
                  <ul className="task-progress-list is-finished">
                    {justFinished.map((task) => (
                      <li key={task.key}>
                        <div className="task-progress-done-row">
                          {/* × 只在已结束的条目上出现：正在跑的任务不允许手动抹掉。 */}
                          <button
                            className={`task-progress-dismiss ${task.ok ? "is-ok" : "is-fail"}`}
                            type="button"
                            onClick={() => dismissFinished(task.key)}
                            aria-label={`移除「${task.title}」这条记录`}
                            title="移除这条记录"
                          >
                            ×
                          </button>
                          <span className={`task-progress-done ${task.ok ? "is-ok" : "is-fail"}`}>
                            <span className="task-progress-done-mark" aria-hidden="true">{task.ok ? "✓" : "!"}</span>
                            <span className="task-progress-done-title">{task.title}</span>
                            <span className="task-progress-done-text">{task.ok ? "已完成" : "已结束（有失败）"}</span>
                          </span>
                        </div>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            )}
          </div>
        )}
      </div>
      {avatarPreviewOpen && avatarSrc && (
        <div className="avatar-preview-layer" onMouseDown={() => setAvatarPreviewOpen(false)} role="dialog" aria-modal="true" aria-label="头像预览">
          <div className="avatar-preview-panel" onMouseDown={(event) => event.stopPropagation()}>
            <button className="avatar-preview-close" type="button" onClick={() => setAvatarPreviewOpen(false)} aria-label="关闭预览">×</button>
            <img className="avatar-preview-img" src={avatarSrc} alt="头像大图" />
          </div>
        </div>
      )}
    </header>
  );
}
