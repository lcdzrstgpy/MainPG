import { Fragment, useEffect, useMemo, useState } from "react";

import { showToast } from "../../../shared/components/toastStore";
import { orderProfitApi } from "../api/orderProfitApi";
import { MonthMultiSelect } from "../components/ChartControls";
import { ShopDataGlyph, type ShopDataGlyphName } from "../components/ShopDataGlyph";
import { EmptyBlock, Metric, MetricBand, SectionCard } from "../components/ShopDataPrimitives";
import { money, numberText } from "../format";
import type { OrderProfitOrdersResponse, OrderProfitStore } from "../types";

type OrderStatusPreset = "all" | "pending" | "shipped" | "signed" | "cancelled";

const STATUS_TABS: Array<{ value: OrderStatusPreset; label: string }> = [
  { value: "all", label: "全部" },
  { value: "pending", label: "待发货" },
  { value: "shipped", label: "已发货" },
  { value: "signed", label: "已签收" },
  { value: "cancelled", label: "已取消" },
];

const STATUS_PATTERN: Record<Exclude<OrderStatusPreset, "all">, RegExp> = {
  pending: /待发货|未接收|待揽收|待处理/,
  shipped: /已发货|运输|派送|待签收|已揽收/,
  signed: /已签收|已完成|已送达/,
  cancelled: /已取消|取消/,
};

// Temu 订单接口有时只返回数字状态码：仅把已确认的码翻译成中文，其余保留原始码并加说明。
const STATUS_CODE_TEXT: Record<string, string> = { "2": "待发货", "5": "已签收" };

function statusLabel(value: string | number | null | undefined): string {
  const text = String(value ?? "").trim();
  if (!text) return "—";
  if (!/^\d+$/.test(text)) return text;
  return STATUS_CODE_TEXT[text] || `状态码 ${text}`;
}

function statusHint(value: string | number | null | undefined): string {
  const text = String(value ?? "").trim();
  if (!text || !/^\d+$/.test(text) || STATUS_CODE_TEXT[text]) return "";
  return "Temu 接口返回的原始状态码，暂未映射为中文";
}

function matchesStatus(order: OrderProfitOrdersResponse["orders"][number], preset: OrderStatusPreset): boolean {
  if (preset === "all") return true;
  const code = String(order.order_status_code || order.order_status || "").trim();
  if (/^\d+$/.test(code)) {
    if (preset === "pending") return code === "2";
    if (preset === "signed") return code === "5";
    return false;
  }
  return STATUS_PATTERN[preset].test(String(order.order_status || ""));
}

function sumKnown(values: Array<number | null | undefined>): number | null {
  const known = values.filter((value): value is number => value !== null && value !== undefined && Number.isFinite(Number(value)));
  return known.length ? known.reduce((sum, value) => sum + Number(value), 0) : null;
}

function defaultFilters() {
  return {
    months: [] as string[],
    store: "",
    keyword: "",
    orderNumbers: "",
    salesZero: false,
    country: "all",
    penalty: "all",
  };
}

export function OrderProfitOrdersTab({
  isActive,
  refreshToken,
  shop = "",
  onOpenCapture,
}: {
  isActive: boolean;
  refreshToken: number;
  shop?: string;
  onOpenCapture?: () => void;
}) {
  const [status, setStatus] = useState<OrderStatusPreset>("all");
  const [draft, setDraft] = useState(defaultFilters);
  const [applied, setApplied] = useState(defaultFilters);
  const [stores, setStores] = useState<OrderProfitStore[]>([]);
  const [data, setData] = useState<OrderProfitOrdersResponse | null>(null);
  const [availableMonths, setAvailableMonths] = useState<string[]>([]);

  // 切换店铺时清空已选月份，交给下面的月份接口重新对齐到该店最近有数据的月份。
  useEffect(() => {
    setApplied((current) => (current.months.length ? { ...current, months: [] } : current));
    setDraft((current) => (current.months.length ? { ...current, months: [] } : current));
  }, [shop]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [reloadToken, setReloadToken] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(50);
  const [sortKey, setSortKey] = useState<"" | "order_time" | "item_count" | "gmv_total" | "sales_payback">("");
  const [sortDir, setSortDir] = useState<"asc" | "desc">("desc");

  useEffect(() => {
    if (!isActive) return;
    let cancelled = false;
    orderProfitApi
      .listStores()
      .then((payload) => {
        if (!cancelled) setStores(payload.stores || []);
      })
      .catch(() => {
        if (!cancelled) setStores([]);
      });
    return () => {
      cancelled = true;
    };
  }, [isActive, refreshToken]);

  useEffect(() => {
    if (!isActive) return;
    // 月份由趋势接口回填后再查明细，避免首次进入用空月份拉全量。
    if (!applied.months.length) return;
    let cancelled = false;
    setLoading(true);
    setError("");
    orderProfitApi
      .orders({
        month: applied.months.join(","),
        store: applied.store,
        keyword: applied.keyword,
        shop,
        limit: 2000,
      })
      .then((payload) => {
        if (!cancelled) setData(payload);
      })
      .catch((cause) => {
        if (!cancelled) setError(cause instanceof Error ? cause.message : String(cause));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [isActive, applied, refreshToken, reloadToken, shop]);

  useEffect(() => {
    if (!isActive) return;
    let cancelled = false;
    orderProfitApi
      .ordersMonths(shop)
      .then((payload) => {
        if (cancelled) return;
        const list = payload.months || [];
        setAvailableMonths(list);
        if (!list.length) setData(null);
        // 首次进入对齐到最近有数据的月份，避免空列表。
        if (list.length) {
          setApplied((current) => (current.months.length ? current : { ...current, months: [list[0]] }));
          setDraft((current) => (current.months.length ? current : { ...current, months: [list[0]] }));
        }
      })
      .catch(() => {
        if (!cancelled) {
          setAvailableMonths([]);
          setData(null);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [isActive, refreshToken, reloadToken, shop]);

  const summary = data?.summary;
  const orders = data?.orders || [];
  const countries = useMemo(
    () => Array.from(new Set(orders.map((order) => order.site).filter(Boolean))),
    [orders],
  );
  const visibleOrders = useMemo(() => {
    const numbers = applied.orderNumbers
      .split(/[\s,，;；]+/)
      .map((value) => value.trim())
      .filter(Boolean);
    return orders.filter((order) => {
      if (!matchesStatus(order, status)) return false;
      if (numbers.length) {
        const haystack = `${order.parent_order_sn} ${order.items.map((item) => item.sub_order_sn).join(" ")}`;
        if (!numbers.some((value) => haystack.includes(value))) return false;
      }
      // 缺失值（null）不属于「为 0」，避免把没采到当成 0 参与筛选。
      if (applied.salesZero && (order.sales_payback == null || Number(order.sales_payback) !== 0)) return false;
      if (applied.country !== "all" && order.site !== applied.country) return false;
      if (applied.penalty === "has" && Number(order.penalty) <= 0) return false;
      if (applied.penalty === "none" && Number(order.penalty) > 0) return false;
      return true;
    });
  }, [orders, applied, status]);
  const filteredSummary = useMemo(() => ({
    order_count: visibleOrders.length,
    sales_payback: sumKnown(visibleOrders.map((order) => order.sales_payback)),
    item_count: visibleOrders.reduce((sum, order) => sum + Number(order.item_count || 0), 0),
    sales_reversal: sumKnown(visibleOrders.map((order) => order.sales_reversal)),
    freight_reversal: sumKnown(visibleOrders.map((order) => order.freight_reversal)),
    settled_total: sumKnown(visibleOrders.map((order) => order.settled_total)),
    penalty: sumKnown(visibleOrders.map((order) => order.penalty)),
  }), [visibleOrders]);
  // 点表头排序：数字列按数值、订单时间按字符串；再点一次切换升降序。
  const sortedOrders = useMemo(() => {
    if (!sortKey) return visibleOrders;
    const factor = sortDir === "asc" ? 1 : -1;
    return [...visibleOrders].sort((left, right) => {
      if (sortKey === "order_time") {
        return String(left.order_time || "").localeCompare(String(right.order_time || "")) * factor;
      }
      return ((Number(left[sortKey]) || 0) - (Number(right[sortKey]) || 0)) * factor;
    });
  }, [visibleOrders, sortKey, sortDir]);
  const totalPages = Math.max(1, Math.ceil(sortedOrders.length / pageSize));
  const currentPage = Math.min(page, totalPages);
  const pagedOrders = useMemo(
    () => sortedOrders.slice((currentPage - 1) * pageSize, currentPage * pageSize),
    [sortedOrders, currentPage, pageSize],
  );
  const toggleSort = (key: typeof sortKey) => {
    if (sortKey === key) {
      setSortDir((value) => (value === "asc" ? "desc" : "asc"));
      return;
    }
    setSortKey(key);
    setSortDir("desc");
  };
  const sortArrow = (key: typeof sortKey) =>
    sortKey === key ? (sortDir === "asc" ? "▲" : "▼") : "↕";
  // 筛选条件、排序或每页条数变化时回到第一页，避免停在空白页。
  useEffect(() => {
    setPage(1);
  }, [status, applied, pageSize, sortKey, sortDir]);
  const primaryCards = [
    { label: "筛选订单数", value: numberText(filteredSummary.order_count), tone: "is-info", hint: "当前筛选结果", glyph: "orders" as ShopDataGlyphName },
    { label: "销售回款", value: filteredSummary.sales_payback === null ? "—" : money(filteredSummary.sales_payback), tone: "is-positive", hint: "— 表示无已采金额", glyph: "wallet" as ShopDataGlyphName },
    { label: "筛选件数", value: numberText(filteredSummary.item_count), tone: "is-info", hint: "当前筛选结果", glyph: "orders" as ShopDataGlyphName },
  ];
  const secondaryCards = [
    { label: "筛选销售冲回", value: filteredSummary.sales_reversal === null ? "—" : money(filteredSummary.sales_reversal), tone: "is-negative" },
    { label: "筛选运费冲回", value: filteredSummary.freight_reversal === null ? "—" : money(filteredSummary.freight_reversal), tone: "is-negative" },
    { label: "筛选结算金额", value: filteredSummary.settled_total === null ? "—" : money(filteredSummary.settled_total), tone: "" },
    { label: "筛选罚款", value: filteredSummary.penalty === null ? "—" : money(filteredSummary.penalty), tone: "is-negative" },
  ];

  const query = () => {
    if (!draft.months.length) {
      showToast("至少选择一个月", "error");
      return;
    }
    setApplied({ ...draft });
  };
  const reset = () => {
    const next = defaultFilters();
    setDraft(next);
    setApplied(next);
  };
  const exportCsv = () => {
    const headers = [
      "店铺", "PO单号", "子订单数", "订单状态", "订单时间", "SKU数", "件数",
      "销售回款", "运费回款", "结算金额", "销售冲回", "运费冲回", "罚款", "笔数", "到账时间", "广告推广费", "SKU", "SPU",
    ];
    const lines = visibleOrders.map((row) => {
      const skuIds = Array.from(new Set(row.items.map((item) => item.sku_id).filter(Boolean))).join(" / ");
      const spuIds = Array.from(new Set(row.items.map((item) => item.spu_id).filter(Boolean))).join(" / ");
      return [
        row.shop_name || row.mall_id, row.parent_order_sn, row.sub_order_count,
        statusLabel(row.order_status), row.order_time, row.sku_count, row.item_count,
        row.sales_payback, row.freight_payback, row.settled_total,
        row.sales_reversal, row.freight_reversal, row.penalty, row.entry_count,
        row.arrived_at, "— 订单级广告费未关联", skuIds, spuIds,
      ];
    });
    const escape = (value: unknown) => `"${String(value ?? "").replace(/"/g, '""')}"`;
    const text = "\uFEFF" + [headers, ...lines].map((line) => line.map(escape).join(",")).join("\r\n");
    const url = URL.createObjectURL(new Blob([text], { type: "text/csv;charset=utf-8" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = `采集数据信息_${applied.months.join("_") || "全部"}.csv`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  const toggle = (key: string) => {
    setExpanded((current) => {
      const next = new Set(current);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  return (
    <section className="op-view">
      <div className="op-view-toolbar">
        <div className="op-tabs">
          {STATUS_TABS.map((tab) => (
            <button
              key={tab.value}
              type="button"
              className={`op-tab ${status === tab.value ? "is-active" : ""}`}
              onClick={() => setStatus(tab.value)}
            >
              {tab.label}
            </button>
          ))}
        </div>
        <span className="op-view-toolbar-meta">
          {loading ? "加载中…" : `共 ${numberText(data?.total ?? 0)} 单${visibleOrders.length !== orders.length ? ` · 筛选后 ${visibleOrders.length}` : ""}`}
        </span>
      </div>

      <div className="op-card op-filter-card">
        <div className="op-filter-row">
          <div className="op-field">
            <span>订单时间（可多选）</span>
            <MonthMultiSelect
              months={availableMonths}
              value={draft.months}
              onChange={(next) => setDraft({ ...draft, months: next })}
            />
          </div>
          <label className="op-field op-field-grow">
            <span>店铺</span>
            <select value={draft.store} onChange={(event) => setDraft({ ...draft, store: event.target.value })}>
              <option value="">全部店铺</option>
              {stores.map((store) => (
                <option key={`${store.id}-${store.name}`} value={store.id || store.name}>
                  {store.name}
                </option>
              ))}
            </select>
          </label>
          <label className="op-field op-field-wide">
            <span>订单号 / SKU / 货号</span>
            <input
              type="text"
              value={draft.keyword}
              placeholder="可输入 PO 单号、子订单号、SKU 或货号"
              onChange={(event) => setDraft({ ...draft, keyword: event.target.value })}
              onKeyDown={(event) => {
                if (event.key === "Enter") query();
              }}
            />
          </label>
          <div className="op-filter-actions">
            <button type="button" className="op-btn op-btn-primary" onClick={query}>
              查询
            </button>
            <button type="button" className="op-btn" onClick={reset}>
              重置
            </button>
          </div>
        </div>

        <details className="op-disclosure op-filter-more">
          <summary>
            <ShopDataGlyph name="search" />
            <span>更多筛选</span>
            <small>国家 · 平台罚款 · 批量订单号</small>
          </summary>
          <div className="op-disclosure-body">
            <div className="op-filter-row op-filter-row-secondary">
              <label className="op-field op-field-wide">
                <span>订单号（可批量，换行/空格/逗号分隔）</span>
                <input
                  type="text"
                  value={draft.orderNumbers}
                  placeholder="多个 PO / 子订单号"
                  onChange={(event) => setDraft({ ...draft, orderNumbers: event.target.value })}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") query();
                  }}
                />
              </label>
              <label className="op-field">
                <span>国家</span>
                <select value={draft.country} onChange={(event) => setDraft({ ...draft, country: event.target.value })}>
                  <option value="all">全部</option>
                  {countries.map((country) => (
                    <option key={country} value={country}>{country}</option>
                  ))}
                </select>
              </label>
              <label className="op-field">
                <span>平台罚款</span>
                <select value={draft.penalty} onChange={(event) => setDraft({ ...draft, penalty: event.target.value })}>
                  <option value="all">全部</option>
                  <option value="has">有罚款</option>
                  <option value="none">无罚款</option>
                </select>
              </label>
              <label className="op-check">
                <input
                  type="checkbox"
                  checked={draft.salesZero}
                  onChange={(event) => setDraft({ ...draft, salesZero: event.target.checked })}
                />
                <span>销售回款为 0</span>
              </label>
            </div>
          </div>
        </details>
      </div>

      {loading && !data ? (
        <MetricBand>
          {Array.from({ length: 4 }).map((_, index) => (
            <div className="op-skeleton op-skeleton-stat" key={index} />
          ))}
        </MetricBand>
      ) : (
        <MetricBand>
          {primaryCards.map((card) => (
            <Metric key={card.label} label={card.label} value={card.value} tone={card.tone} hint={card.hint} glyph={card.glyph} />
          ))}
        </MetricBand>
      )}

      <details className="op-disclosure">
        <summary>
          <ShopDataGlyph name="cost" />
          <span>成本与费用明细</span>
          <small>已结算 · 冲回 · 采购 · 头程 · 尾程 · 罚款 · 广告</small>
        </summary>
        <div className="op-disclosure-body">
          <div className="op-stats-grid op-secondary-grid">
            {secondaryCards.map((card) => (
              <div className={`op-stat ${card.tone === "is-negative" ? "is-loss" : ""}`} key={card.label}>
                <span>{card.label}</span>
                <strong className={card.tone}>{card.value}</strong>
              </div>
            ))}
          </div>
        </div>
      </details>

      {error ? <div className="op-alert is-error">{error}</div> : null}

      <SectionCard
        className="op-section-table"
        title="采集数据信息"
        desc="筛选历史采集订单；展开查看 SKU、冲回、成本参考与运单号。利润核算暂不展示。"
        icon="receipt"
        scene="orders"
        meta={
          <div className="op-table-meta">
            {summary?.missing_declared ? <span className="op-chip is-warn">申报价待补 {summary.missing_declared} 行</span> : null}
            {summary?.missing_gmv ? <span className="op-chip is-warn">GMV 待补 {summary.missing_gmv} 行</span> : null}
            {summary?.missing_purchase_sku ? <span className="op-chip is-warn">采购成本待补 {summary.missing_purchase_sku} SKU</span> : null}
            {summary?.missing_weight_sku ? <span className="op-chip is-warn">重量待补 {summary.missing_weight_sku} SKU</span> : null}
            {!summary?.missing_declared && !summary?.missing_gmv && !summary?.missing_purchase_sku && !summary?.missing_weight_sku ? (
              <span className="op-chip is-ok">金额与成本已齐</span>
            ) : null}
          </div>
        }
        action={
          <div className="op-section-actions">
            <button type="button" className="op-btn op-btn-sm" disabled={!visibleOrders.length} onClick={exportCsv}>
              导出
            </button>
            <button type="button" className="op-btn op-btn-sm" onClick={() => setReloadToken((value) => value + 1)}>
              刷新
            </button>
          </div>
        }
      >
        <div className={`op-table-wrap ${loading ? "is-loading" : ""}`}>
          <table className="op-table op-table-orders">
            <thead>
              <tr>
                <th className="op-col-exp" />
                <th>店铺</th>
                <th>PO-单号</th>
                <th>订单状态</th>
                <th><button type="button" className={`op-th-sort ${sortKey === "order_time" ? "is-active" : ""}`} onClick={() => toggleSort("order_time")}>订单时间<i>{sortArrow("order_time")}</i></button></th>
                <th><button type="button" className={`op-th-sort ${sortKey === "item_count" ? "is-active" : ""}`} onClick={() => toggleSort("item_count")}>SKU/件数<i>{sortArrow("item_count")}</i></button></th>
                <th className="op-num"><button type="button" className={`op-th-sort ${sortKey === "sales_payback" ? "is-active" : ""}`} onClick={() => toggleSort("sales_payback")}>销售回款<i>{sortArrow("sales_payback")}</i></button></th>
                <th className="op-num">运费回款</th>
                <th className="op-num">结算金额</th>
                <th className="op-num">销售冲回</th>
                <th className="op-num">运费冲回</th>
                <th className="op-num">广告推广费</th>
                <th className="op-num">罚款</th>
                <th>到账时间 / 笔数</th>
              </tr>
            </thead>
            <tbody>
              {!visibleOrders.length && !loading ? (
                <tr>
                  <td colSpan={14}>
                    <EmptyBlock
                      compact
                      art="orders"
                      title={orders.length ? "当前筛选没有订单" : "还没有订单数据"}
                      desc={
                        orders.length
                          ? "调整订单号、国家或罚款筛选后再试。"
                          : "去「数据采集」页签，先在 Temu 订单列表页采集，再打开订单详情页补金额。"
                      }
                      action={
                        !orders.length && onOpenCapture ? (
                          <button type="button" className="op-btn op-btn-primary op-btn-sm" onClick={onOpenCapture}>
                            去数据采集
                          </button>
                        ) : null
                      }
                    />
                  </td>
                </tr>
              ) : null}
              {pagedOrders.map((row) => {
                const orderKey = `${row.shop_name || row.mall_id}|${row.parent_order_sn}`;
                const open = expanded.has(orderKey);
                return (
                  <FragmentRow
                    key={orderKey}
                    row={row}
                    open={open}
                    onToggle={() => toggle(orderKey)}
                  />
                );
              })}
            </tbody>
          </table>
        </div>
        <div className="op-pager">
          <span className="op-pager-info">
            共 {visibleOrders.length} 单 · 第 {currentPage}/{totalPages} 页
          </span>
          <label className="op-pager-size">
            <span>每页</span>
            <select
              value={pageSize}
              onChange={(event) => setPageSize(Number(event.target.value))}
            >
              <option value={20}>20</option>
              <option value={50}>50</option>
              <option value={100}>100</option>
            </select>
          </label>
          <div className="op-pager-actions">
            <button
              type="button"
              className="op-btn op-btn-sm"
              disabled={currentPage <= 1}
              onClick={() => setPage((value) => Math.max(1, value - 1))}
            >
              上一页
            </button>
            <button
              type="button"
              className="op-btn op-btn-sm"
              disabled={currentPage >= totalPages}
              onClick={() => setPage((value) => Math.min(totalPages, value + 1))}
            >
              下一页
            </button>
          </div>
        </div>
      </SectionCard>
    </section>
  );
}

function FragmentRow({
  row,
  open,
  onToggle,
}: {
  row: OrderProfitOrdersResponse["orders"][number];
  open: boolean;
  onToggle: () => void;
}) {
  return (
    <>
      <tr className="op-order-row">
        <td className="op-col-exp">
          <button
            type="button"
            className={`op-expander${open ? " is-open" : ""}`}
            onClick={onToggle}
            aria-expanded={open}
            aria-label={open ? "收起子订单" : "展开子订单"}
          >
            ▶
          </button>
        </td>
        <td>
          <div className="op-store">
            <span className="op-store-name">{row.shop_name || row.mall_id || "—"}</span>
            {row.mall_id && row.shop_name ? <small>{row.mall_id}</small> : null}
          </div>
        </td>
        <td className="op-mono">{row.parent_order_sn}</td>
        <td>
          <span className="op-badge" title={statusHint(row.order_status_code || row.order_status)}>{statusLabel(row.order_status_code || row.order_status)}</span>
        </td>
        <td className="op-muted">{row.order_time || "—"}</td>
        <td>{row.sku_count} / {row.item_count}</td>
        <td className="op-num">{money(row.sales_payback)}</td>
        <td className="op-num">{money(row.freight_payback)}</td>
        <td className="op-num">{money(row.settled_total)}</td>
        <td className="op-num">{money(row.sales_reversal)}</td>
        <td className="op-num">{money(row.freight_reversal)}</td>
        <td className="op-num">{row.ad_cost == null ? "—" : money(row.ad_cost)}</td>
        <td className="op-num">{row.penalty == null ? "—" : money(row.penalty)}</td>
        <td>{row.arrived_at || "—"}{row.entry_count ? ` · ${row.entry_count} 笔` : ""}</td>
      </tr>
      {open ? (
        <tr className="op-detail-row">
          <td colSpan={14}>
            <div className="op-sub-table-wrap">
              <table className="op-table op-sub-table">
                <thead>
                  <tr>
                    <th>子订单号</th>
                    <th>SKC</th>
                    <th>SKU / 货号</th>
                    <th>商品</th>
                    <th className="op-num">件数</th>
                    <th className="op-num">申报价</th>
                    <th className="op-num">尾程(CNY)</th>
                    <th className="op-num">SKU 成本</th>
                    <th>运单号</th>
                  </tr>
                </thead>
                <tbody>
                  {row.items.map((item) => (
                    <tr key={item.id}>
                      <td className="op-mono">{item.sub_order_sn || "—"}</td>
                      <td className="op-mono">{item.skc_id || item.skc_code || "—"}</td>
                      <td>
                        <span className="op-mono">{item.sku_id || "—"}</span>
                        {item.ext_code ? <small className="op-block">{item.ext_code}</small> : null}
                      </td>
                      <td className="op-title" title={item.goods_name}>{item.goods_name || "—"}</td>
                      <td className="op-num">{item.quantity}</td>
                      <td className="op-num">{money(item.declared_price)}</td>
                      <td className="op-num">{money(item.tail_freight_cny)}</td>
                      <td className="op-num">
                        {item.sku_manual_cost_cny === null || item.sku_manual_cost_cny === undefined ? (
                          <span className="op-chip is-warn">待填</span>
                        ) : (
                          money(item.sku_manual_cost_cny ?? item.purchase_cost_cny)
                        )}
                      </td>
                      <td className="op-mono">{item.tracking_no || "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </td>
        </tr>
      ) : null}
    </>
  );
}

