import { useEffect, useMemo, useState } from 'react';
import { ppRequest, type ApiContext } from '../api/client';

const API_BASE = '/api/product-processing';
// 实时面板轮询节奏：比主结果页（1s）慢一点，避免同一任务两条高频请求叠加。
const LIVE_POLL_MS = 2500;
const LIVE_POLL_HIDDEN_MS = 8000;
const LIVE_POLL_TERMINAL_MS = 10_000;

const KIND_LABELS: Record<string, string> = {
  main: '主图',
  carousel: '轮播',
  detail: '详情',
  sku: '规格',
  summary: '四宫格标定图',
  generated: '生成图',
  other: '其他',
};

const STATUS_LABELS: Record<string, string> = {
  running: '处理中',
  completed: '已完成',
  failed: '失败',
  skipped: '跳过',
  pending: '排队中',
  attention_required: '待确认',
};

type LiveMedia = {
  asset_id: string;
  preview_url: string;
  stage: string;
  kind: string;
  width: number;
  height: number;
  text_review_status: string;
};

type LiveItem = {
  item_id: number;
  product_draft_id: number;
  skc: string;
  title: string;
  status: string;
  stage_text: string;
  media: LiveMedia[];
  media_count: number;
  updated_at: string;
};

type LiveSnapshot = {
  task_id: number;
  task_status: string;
  total_count: number;
  processed_count: number;
  /** 全量任务的状态计数（明细只回传处理中 + 最近完成的若干条，不能用它统计）。 */
  status_counts?: Record<string, number>;
  items: LiveItem[];
};

type Props = {
  ctx: ApiContext;
  taskId: number;
  open: boolean;
  isActive?: boolean;
  /** 主结果页当前的运行状态；用于决定终态后是否还要继续追跟。 */
  taskActive?: boolean;
  onClose: () => void;
};

const TERMINAL_STATUSES = new Set(['completed', 'failed', 'partial_failure', 'cancelled']);

function formatElapsedText(text: string): string {
  return text.replace(/^.*?·\s*/, '').trim() || text;
}

export function ProcessingLivePanel({ ctx, taskId, open, isActive = true, taskActive, onClose }: Props) {
  const [snapshot, setSnapshot] = useState<LiveSnapshot | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  // 用户手动收起单条商品时不应被下一轮轮询重新展开。
  const [collapsedIds, setCollapsedIds] = useState<Set<number>>(() => new Set());
  const [zoomMedia, setZoomMedia] = useState<LiveMedia | null>(null);

  useEffect(() => {
    if (!open) return;
    if (typeof document !== 'undefined' && document.visibilityState !== 'hidden' && !isActive) {
      // 页签在后台：不做任何事情，等切回再拉，避免无谓请求。
      return;
    }
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let lastPayload = '';
    const poll = async () => {
      try {
        const data = await ppRequest<LiveSnapshot>(
          ctx,
          `${API_BASE}/tasks/${taskId}/live`,
        );
        if (stopped) return;
        setError('');
        const payload = JSON.stringify(data);
        if (payload !== lastPayload) {
          lastPayload = payload;
          setSnapshot(data);
        }
        setLoading(false);
        const terminal = TERMINAL_STATUSES.has(data.task_status);
        if (terminal && taskActive === false) {
          timer = setTimeout(poll, LIVE_POLL_TERMINAL_MS);
          return;
        }
        const hidden = typeof document !== 'undefined' && document.visibilityState === 'hidden';
        timer = setTimeout(poll, hidden ? LIVE_POLL_HIDDEN_MS : LIVE_POLL_MS);
      } catch (err) {
        if (stopped) return;
        setError(err instanceof Error ? err.message : '实时快照读取失败');
        setLoading(false);
        timer = setTimeout(poll, LIVE_POLL_HIDDEN_MS);
      }
    };
    setLoading(true);
    void poll();
    return () => {
      stopped = true;
      if (timer) clearTimeout(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, taskId, ctx.workspaceId, isActive, taskActive]);

  // Esc 逐层关闭：先收大图，再收面板。
  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      if (zoomMedia) setZoomMedia(null);
      else onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, zoomMedia, onClose]);

  const items = snapshot?.items ?? [];

  const timeline = useMemo(() => {
    if (!snapshot) return [];
    const counts = snapshot.status_counts ?? {};
    const running = counts.running ?? items.filter((x) => x.status === 'running').length;
    const completed = counts.completed ?? items.filter((x) => x.status === 'completed').length;
    const failed = counts.failed ?? items.filter((x) => x.status === 'failed').length;
    const queued = Math.max(0, snapshot.total_count - running - completed - failed - (counts.skipped ?? 0));
    return [
      { key: 'queued', label: '排队', count: queued },
      { key: 'running', label: '处理中', count: running },
      { key: 'completed', label: '已完成', count: completed },
      { key: 'failed', label: '失败', count: failed },
    ];
  }, [snapshot, items]);

  // 处理中的排最前（用户最关心），其余按更新时间倒序，刚出图的那条自然冒到上面。
  const orderedItems = useMemo(() => {
    const rank = (item: LiveItem) => (item.status === 'running' ? 0 : 1);
    return [...items].sort((a, b) => {
      const byStatus = rank(a) - rank(b);
      if (byStatus !== 0) return byStatus;
      return String(b.updated_at || '').localeCompare(String(a.updated_at || ''));
    });
  }, [items]);

  const toggleCollapse = (draftId: number) => {
    setCollapsedIds((prev) => {
      const next = new Set(prev);
      if (next.has(draftId)) next.delete(draftId);
      else next.add(draftId);
      return next;
    });
  };

  // 处理中但还没出图的条目：说明仍处在文本/提示词阶段，给用户一个「正在干活」的信号。
  const preparingCount = items.filter(
    (item) => item.status === 'running' && item.media_count === 0,
  ).length;

  if (!open) return null;

  return (
    <div className="pp-live-root" role="complementary" aria-label="处理详情实时面板">
      <div className="pp-live-head">
        <div className="pp-live-head-title">
          <strong>处理详情</strong>
          <span className="pp-live-head-sub">
            {snapshot
              ? `已处理 ${snapshot.processed_count} / ${snapshot.total_count}`
              : loading
                ? '正在建立实时连接…'
                : '暂无数据'}
          </span>
        </div>
        <button type="button" className="pp-live-close" onClick={onClose} aria-label="关闭实时面板">×</button>
      </div>

      {error && <div className="pp-live-error" role="alert">{error}</div>}

      {snapshot && (
        <div className="pp-live-steps" aria-label="处理步骤">
          {timeline.map((step) => (
            <div className={`pp-live-step pp-live-step-${step.key}`} key={step.key}>
              <span className="pp-live-step-dot" />
              <span className="pp-live-step-label">{step.label}</span>
              <span className="pp-live-step-count">{step.count}</span>
            </div>
          ))}
          {preparingCount > 0 && (
            <div className="pp-live-step pp-live-step-media">
              <span className="pp-live-step-dot" />
              <span className="pp-live-step-label">文本阶段</span>
              <span className="pp-live-step-count">{preparingCount}</span>
            </div>
          )}
        </div>
      )}

      <div className="pp-live-body">
        {items.length === 0 && loading && (
          <div className="pp-live-empty"><i className="app-spinner is-sm" aria-hidden="true" />正在读取已生成的图片…</div>
        )}
        {items.length === 0 && !loading && (
          <div className="pp-live-empty">暂无进行中或刚完成的链接。</div>
        )}
        {orderedItems.map((item) => {
          const collapsed = collapsedIds.has(item.product_draft_id);
          return (
            <div className="pp-live-item" key={`${item.item_id}-${item.product_draft_id}`}>
              <button
                type="button"
                className="pp-live-item-head"
                onClick={() => toggleCollapse(item.product_draft_id)}
                aria-expanded={!collapsed}
              >
                <span className={`pp-live-status pp-live-status-${item.status}`}>
                  {STATUS_LABELS[item.status] || item.status}
                </span>
                <span className="pp-live-item-title">{item.title || item.skc || `草稿 ${item.product_draft_id}`}</span>
                <span className="pp-live-item-count">
                  {item.media_count > 0 ? `${item.media_count} 张已出` : '等待出图'}
                  <span className={`pp-live-caret${collapsed ? ' is-collapsed' : ''}`} aria-hidden="true" />
                </span>
              </button>
              {!collapsed && (
                <>
                  {item.stage_text && (
                    <div className="pp-live-item-stage">{formatElapsedText(item.stage_text)}</div>
                  )}
                  {item.media.length > 0 ? (
                    <div className="pp-live-media-grid">
                      {item.media.map((media) => (
                        <figure
                          key={media.asset_id}
                          className={`pp-live-media pp-live-media-${media.kind}${media.text_review_status === 'qc_failed' ? ' is-qc-failed' : ''}`}
                          title={KIND_LABELS[media.kind] || media.kind}
                          onClick={() => setZoomMedia(media)}
                        >
                          <img src={media.preview_url} alt={KIND_LABELS[media.kind] || '生成图片'} loading="lazy" />
                          <figcaption>{KIND_LABELS[media.kind] || '图片'}</figcaption>
                        </figure>
                      ))}
                    </div>
                  ) : (
                    <div className="pp-live-media-empty">
                      {item.status === 'running' ? (
                        <><i className="app-spinner is-sm" aria-hidden="true" />图片生成中…</>
                      ) : (
                        '本条未产出图片'
                      )}
                    </div>
                  )}
                </>
              )}
            </div>
          );
        })}
      </div>

      {zoomMedia && (
        <div className="pp-live-zoom" role="dialog" aria-modal="true" onClick={() => setZoomMedia(null)}>
          <img src={zoomMedia.preview_url} alt="查看大图" />
          <span className="pp-live-zoom-hint">点击任意位置关闭</span>
        </div>
      )}
    </div>
  );
}
