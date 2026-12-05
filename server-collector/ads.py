from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from settlement import tick_consent, collection_range, range_timestamps

ADS_URL = 'https://ads.temu.com/data-report.html'
SELLER_URL = 'https://agentseller.temu.com/activity/marketing-tools'
QUERY = '/api/v1/coconut/reports/queryReports'
DETAIL = '/api/v1/coconut/ad/ads_report'
TZ = timezone(timedelta(hours=8))

# 推广平台的登录方式卡片：第二个是「非当地卖家」（跨境卖家），点卡片里的按钮才会弹授权窗口。
OVERSEAS_ENTRY_JS = """() => {
  const cards = Array.from(document.querySelectorAll('[class*="_241iGCxz"]'))
      .filter((n) => (n.innerText || '').includes('非当地卖家'));
  if (!cards.length) return 'no-card';
  const button = cards[cards.length - 1].querySelector('[role=button]');
  if (!button) return 'no-button';
  button.click();
  return 'ok';
}"""


def aggregate_product_rows(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    products: dict[str, dict[str, Any]] = {}
    raw_count = 0
    for window_row in rows:
        record = window_row.get("record") or {}
        ad_id = str(record.get("ad_id") or "")
        goods_id = str(record.get("goods_id") or "").strip()
        spu_id = str(record.get("spu_id") or "").strip()
        # 费用要落到具体链接：同一 goods_id 下若有不同 SPU，不能合并成一行。
        key = f"goods:{goods_id}:{spu_id}" if goods_id else f"missing:{ad_id or raw_count}"
        product = products.setdefault(key, {
            "goods_id": goods_id,
            "spu_id": spu_id,
            "title": str(record.get("goods_title") or ""),
            "image_url": str(record.get("goods_image_url") or ""),
            "spend_minor": 0,
            "spend_complete": True,
            "record_count": 0,
            "ad_ids": [],
            "windows": [],
            "missing_goods_id": not bool(goods_id),
        })
        product["record_count"] += 1
        raw_count += 1
        if ad_id and ad_id not in product["ad_ids"]:
            product["ad_ids"].append(ad_id)
        window = (window_row.get("window_start"), window_row.get("window_end"))
        if window not in product["windows"]:
            product["windows"].append(window)
        for field, source in (("title", "goods_title"), ("image_url", "goods_image_url"), ("spu_id", "spu_id")):
            if record.get(source):
                product[field] = str(record[source])
        product["window_count"] = len(product["windows"])
        metric = (((record.get("summary") or {}).get("spend") or {}).get("total") or {})
        try:
            amount = Decimal(str(metric.get("val")))
            if not amount.is_finite():
                raise InvalidOperation
            product["spend_minor"] += int(amount)
        except (InvalidOperation, TypeError, ValueError):
            product["spend_complete"] = False
        product["spend"] = str((Decimal(product["spend_minor"]) / 100).quantize(Decimal("0.01")))
    return list(products.values()), raw_count


def lookup_spus_by_sku(runner, account_id: str, sku_ids: list[str], *, page: Any | None = None, context: Any | None = None) -> dict[str, Any]:
    """商品列表精确 SKU 查询；仅接受同一列表行同时包含 SKU 与 SPU 的明确结果。"""
    requested = list(dict.fromkeys(str(value).strip() for value in sku_ids if str(value).strip()))
    if not requested:
        return {"mapping": {}, "unmatched": []}
    owns_context = context is None
    playwright = runner._launch() if owns_context else None
    try:
        if owns_context:
            context = runner._context(playwright, account_id)
            context.unroute("**/*")
            page = context.pages[0] if context.pages else context.new_page()
            page.goto("https://seller.kuajingmaihuo.com/goods/list", wait_until="domcontentloaded", timeout=45000)
        elif page is None:
            return {"ok": False, "waiting_human": True, "message": "缺少当前店铺浏览器页面"}
        else:
            # 复用联动流程的页面时也要先进入商品列表，不能沿用对账中心页面。
            page.goto("https://seller.kuajingmaihuo.com/goods/list", wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(1500)
        if "/auth/" in page.url or "seller-login" in page.url:
            return {"ok": False, "waiting_human": True,
                    "message": "商品管理未使用当前店铺登录态，请先恢复该店铺会话"}
        account = runner._store.get_account(account_id) if runner._store else {}
        expected_shop = str((account or {}).get("shop_name") or "")
        if not expected_shop or expected_shop not in _body(page):
            return {"ok": False, "waiting_human": True,
                    "message": "商品管理当前店铺身份与订单店铺不一致，停止 SPU 映射"}
        page.get_by_text("查询", exact=True).first.wait_for(state="visible", timeout=25000)
        if urlsplit(page.url).hostname == "seller.kuajingmaihuo.com":
            # 商家中心和区域商品列表是不同入口；走页面授权才能继承同店身份。
            page.get_by_text("美国", exact=True).last.click(timeout=5000)
            authorize = page.get_by_text("确认授权并前往", exact=True)
            authorize.wait_for(state="visible", timeout=8000)
            modal = page.locator('[data-testid="beast-core-modal"]:visible')
            if not modal.count() or expected_shop not in modal.inner_text():
                return {"ok": False, "waiting_human": True,
                        "message": "商品区域授权未确认当前店铺身份，停止查询"}
            authorize.click(timeout=5000)
            page.wait_for_url("https://agentseller.temu.com/goods/list**", timeout=30000)
            page.get_by_text("查询", exact=True).first.wait_for(state="visible", timeout=25000)
            if expected_shop not in _body(page):
                return {"ok": False, "waiting_human": True,
                        "message": "商品区域跳转后店铺身份不一致，停止查询"}
        # 消息抽屉会异步弹出并遮挡查询按钮，只关闭普通消息层。
        drawer = page.locator('[data-testid="beast-core-drawer"]:visible')
        try:
            drawer.first.wait_for(state="visible", timeout=3000)
        except Exception:
            pass
        if drawer.count():
            close = drawer.locator('[data-testid="beast-core-icon-close"]')
            if close.count():
                close.first.click(timeout=5000)
                drawer.first.wait_for(state="hidden", timeout=5000)
        sku_inputs = page.locator("input").evaluate_all(
            "els => els.some(e => e.value === 'SKU(精准查询)')"
        )
        if not sku_inputs:
            return {"ok": False, "waiting_human": True,
                    "message": "商品列表没有选中的 SKU 精确查询控件，不能安全映射"}
        fields = page.locator('input[placeholder="多个查询请空格或逗号依次输入"]')
        if fields.count() < 2:
            return {"ok": False, "waiting_human": True,
                    "message": "商品列表 SKU 查询输入框结构未确认"}
        mapping: dict[str, str] = {}
        unmatched: list[str] = []
        for start in range(0, len(requested), 20):
            batch = requested[start:start + 20]
            fields.nth(1).fill(" ".join(batch))
            page.get_by_text("查询", exact=True).first.click(timeout=10000)
            page.wait_for_timeout(1800)
            body = page.locator("body").inner_text().replace("\u200b", "")
            if "共有 0 条" in body:
                unmatched.extend(batch)
                continue
            rows = page.locator("tbody tr")
            found: dict[str, set[str]] = {sku: set() for sku in batch}
            for index in range(rows.count()):
                row = rows.nth(index)
                text = row.inner_text(timeout=2000)
                spu_match = re.search(r"SPU\s*ID\s*[：:]?\s*(\d+)", text, re.I)
                if not spu_match:
                    continue
                spu = spu_match.group(1)
                try:
                    cells = row.locator("td").all_inner_texts()
                    row_text = " ".join(cells)
                except Exception:
                    row_text = text
                row_skus = {value for value in re.findall(r"\b\d{6,20}\b", row_text)}
                for sku in batch:
                    if sku in row_skus:
                        found[sku].add(spu)
            for sku in batch:
                if len(found[sku]) == 1:
                    mapping[sku] = next(iter(found[sku]))
                else:
                    unmatched.append(sku)
        return {"ok": not unmatched, "mapping": mapping, "unmatched": unmatched,
                "message": "" if not unmatched else f"有 {len(unmatched)} 个 SKU 未得到唯一 SPU"}
    finally:
        if owns_context:
            if context is not None:
                context.close()
            if playwright is not None:
                playwright.stop()


def _wait(page, runner, condition, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        runner._settle_gate()
        if condition():
            return True
        page.wait_for_timeout(300)
    return False


def _body(page):
    return page.locator('body').inner_text(timeout=4000).replace('\u200b', '')


def _region_us(page):
    return bool(re.search(r'当前区域\s*[:：]\s*美国', _body(page)))


def _ready(page):
    node = page.get_by_text('数据报表', exact=True).first
    return node.count() and node.is_visible()


def _agreement(page):
    return '我已阅读并同意' in _body(page)


def _safe_wait_page(page, milliseconds: int) -> bool:
    """授权窗口随时可能自己关闭，等待不能把整个任务带崩。"""
    try:
        page.wait_for_timeout(milliseconds)
        return True
    except Exception:  # noqa: BLE001
        return False


def _find_login_page(context, page):
    """推广平台授权窗口可能落在 seller-login 或 activity-login。"""
    for candidate in context.pages:
        if candidate is page:
            continue
        url = candidate.url or ''
        if 'activity-login' in url or 'seller-login' in url:
            return candidate
    return None


def _ads_login(runner, job, context, page) -> None:
    """推广平台是独立登录域，不继承卖家中心会话；这里自动完成一次授权登录。

    顺序：卖家中心站点授权 → 推广平台「登录」→ 非当地卖家 → 授权窗口填账号密码。
    授权窗口里的协议勾选和「授权登录」都是店铺自己的授权，不涉及绕过验证码；
    真需要短信时把 need_code 抛给界面，由人工填一次。
    """
    job.step, job.progress = '授权推广平台', 8
    page.goto(SELLER_URL, wait_until='domcontentloaded', timeout=45000)
    for _ in range(2):
        if '/auth/authentication' not in page.url:
            break
        try:
            with context.expect_page(timeout=12000) as popup:
                page.locator('[class*="authentication_goto"]').first.click()
            auth = popup.value
        except Exception:  # noqa: BLE001
            break
        auth.wait_for_load_state('domcontentloaded')
        if not runner._confirm_authorize(auth, timeout_seconds=5):
            runner._login_with_saved_credentials(auth, job, SELLER_URL)
        try:
            auth.wait_for_timeout(4000)
        except Exception:  # noqa: BLE001
            pass
        page.wait_for_timeout(4000)

    page.goto(ADS_URL, wait_until='domcontentloaded', timeout=45000)
    _wait(page, runner, lambda: _ready(page) or _agreement(page), 10)
    if _ready(page) or _agreement(page):
        return

    job.step, job.progress = '打开推广平台登录', 10
    try:
        page.get_by_text('登录', exact=True).last.click(timeout=8000)
    except Exception:  # noqa: BLE001
        raise RuntimeError('推广平台登录页没有「登录」入口，请通过实时画面确认页面状态')
    page.wait_for_timeout(2500)
    if page.evaluate(OVERSEAS_ENTRY_JS) != 'ok':
        raise RuntimeError('推广平台没有「非当地卖家」登录入口，请通过实时画面确认')
    login_page = None
    for _ in range(15):
        login_page = _find_login_page(context, page)
        if login_page is not None:
            break
        page.wait_for_timeout(700)
    if login_page is None:
        raise RuntimeError('推广平台没有打开登录窗口，请稍后在实时画面点一次「打开推广平台」')

    login_page.wait_for_load_state('domcontentloaded')
    _safe_wait_page(login_page, 1200)
    tick_consent(login_page)
    account = runner._store.get_account(job.account_id) if runner._store else None
    creds = (runner._store.get_credentials(job.account_id) if runner._store else {}) or {}
    phone = str(creds.get('phone') or (account or {}).get('phone') or '')
    password = str(creds.get('password') or '')
    if not phone or not password:
        raise RuntimeError('该账号没有保存手机号/密码，无法自动完成推广平台授权，请在左侧补充后再采集')
    if not runner._fill_login_fields(login_page, phone, password):
        raise RuntimeError('推广平台授权页找不到账号密码输入框，请在实时画面手动完成一次授权')

    job.step, job.progress = '提交推广平台授权', 14
    try:
        login_page.evaluate("""() => {
            const button = Array.from(document.querySelectorAll('button'))
                .find((b) => (b.innerText || '').includes('授权登录'));
            if (button) button.click();
        }""")
        login_page.wait_for_timeout(5000)
    except Exception:  # noqa: BLE001 - 授权成功时窗口会自己关掉
        pass

    try:
        needs_code = runner._needs_code(login_page)
    except Exception:  # noqa: BLE001
        needs_code = False
    if needs_code:
        job.step = '等待验证码'
        job.message = '推广平台授权需要短信验证码，请在店铺卡片里填写'
        runner._request_code(login_page)
        job.need_code = True
        deadline = time.time() + 300
        while time.time() < deadline:
            if job.code_event.wait(timeout=2):
                break
            try:
                if login_page.is_closed():
                    break
            except Exception:  # noqa: BLE001
                break
        job.need_code = False
        if job.code_value:
            runner._fill_code(login_page, job.code_value)
            _safe_wait_page(login_page, 5000)

    for _ in range(20):
        try:
            if login_page.is_closed():
                break
        except Exception:  # noqa: BLE001
            break
        login_page.wait_for_timeout(1000)

    page.wait_for_timeout(3000)
    page.goto(ADS_URL, wait_until='domcontentloaded', timeout=45000)
    _wait(page, runner, lambda: _ready(page) or _agreement(page), 15)
    if not _ready(page) and not _agreement(page):
        raise RuntimeError('推广平台授权未完成，请通过实时画面登录一次后重试')


def collect_ads(runner, job, *, spus: list[str] | None = None, page: Any | None = None, context: Any | None = None):
    date_range = getattr(job, '_collection_range', None) or collection_range(runner._store)
    owns_context = context is None
    playwright = runner._launch() if owns_context else None
    try:
        job.step, job.progress = '打开推广平台', 5
        if owns_context:
            context = runner._context(playwright, job.account_id)
            context.unroute('**/*')
            page = context.pages[0] if context.pages else context.new_page()
        elif page is None:
            raise RuntimeError('缺少当前店铺广告页面')
        captured = {}

        def record(response):
            path = urlsplit(response.url).path
            if path not in (QUERY, DETAIL):
                return
            try:
                data = response.json()
                if data.get('success') is True:
                    captured[path] = (response.request, data)
            except Exception:
                pass

        context.on('response', record)
        page.goto(ADS_URL, wait_until='domcontentloaded', timeout=45000)
        _wait(page, runner, lambda: _ready(page) or _agreement(page), 12)
        if not _ready(page) and not _agreement(page):
            _ads_login(runner, job, context, page)
        if _agreement(page):
            raise RuntimeError('需要店铺主账号在推广平台签署服务协议，签署后重试')
        if not _ready(page):
            raise RuntimeError('推广平台登录未完成，请通过实时画面登录后重试')
        account = runner._store.get_account(job.account_id) or {}
        shop = account.get('shop_name') or ''
        if not shop or shop not in _body(page):
            raise RuntimeError('推广平台店铺身份与登记店铺不一致，已停止采集')
        job.step, job.progress = '确认美国区域', 25
        if not _region_us(page):
            # 区域下拉的选项里有隐藏节点，按「可见 + 文本完全相等」点才不会点到隐藏副本。
            page.evaluate("""() => {
                const el = document.querySelector('span[class*="_3mBHNcKV"]')
                    || Array.from(document.querySelectorAll('*')).find((n) => !n.children.length
                        && (n.innerText || '').trim() === '全球（除美国,欧区）' && n.offsetParent);
                if (el) el.click();
            }""")
            page.wait_for_timeout(1500)
            page.evaluate("""() => {
                const el = Array.from(document.querySelectorAll('*')).find((n) => !n.children.length
                    && (n.innerText || '').trim() === '美国' && n.offsetParent);
                if (el) el.click();
            }""")
            if not _wait(page, runner, lambda: _region_us(page), 15):
                raise RuntimeError('美国区域切换未生效')
        captured.clear()
        page.goto(ADS_URL, wait_until='domcontentloaded', timeout=45000)
        if not _wait(page, runner, lambda: QUERY in captured, 10):
            page.get_by_text('近30日', exact=True).click()
            if not _wait(page, runner, lambda: QUERY in captured, 12):
                page.get_by_text('今日', exact=True).click()
                if not _wait(page, runner, lambda: QUERY in captured, 12):
                    raise RuntimeError('报表脚本尚未就绪，未获得有效查询响应')
        if not _region_us(page) or shop not in _body(page):
            raise RuntimeError('报表区域或店铺身份校验失败')
        if runner._temu_workflow:
            runner._store.save_snapshot(job.account_id, "ads_probe", {
                "ok": True, "shop_name": shop, "region": "美国", **date_range,
                "actual_start_at": None, "actual_end_at": None, "coverage_complete": False,
                "fetched_at": datetime.now(TZ).isoformat(timespec="seconds"),
            })
        request, initial = captured[QUERY]
        sites = (initial.get('result') or {}).get('select_site_info_list') or []
        if not sites or any(x.get('site_id') != 100 for x in sites):
            raise RuntimeError('报表接口未确认美国站点')
        now = datetime.now(TZ)
        requested_ts, end_ts = range_timestamps(date_range)
        allowed = (initial.get('result') or {}).get('allowed_start_ts')
        if not isinstance(allowed, (int, float)):
            raise RuntimeError('平台未返回历史日期边界，无法确认覆盖')
        actual_ts = max(requested_ts, int(allowed))
        if actual_ts > end_ts:
            raise RuntimeError('平台可查历史边界晚于请求结束日期，无法采集该范围')

        query_deadline = time.monotonic() + 240

        def call(req, payload):
            runner._settle_gate()
            if time.monotonic() > query_deadline:
                raise RuntimeError('商品报表采集超过本次时间上限，未保存不完整结果，请稍后重试')
            # 降低翻页与窗口查询的连续请求频率。
            page.wait_for_timeout(1500)
            runner._settle_gate()
            headers = {k: v for k, v in req.all_headers().items()
                       if k.lower() not in ('cookie', 'host', 'content-length') and not k.startswith(':')}
            response = context.request.post(req.url, data=json.dumps(payload), headers=headers, timeout=45000)
            data = response.json()
            if data.get('success') is not True:
                raise RuntimeError(('商品明细' if urlsplit(req.url).path == DETAIL else '店铺汇总') + '查询失败，错误码 ' + str(data.get('error_code')) + '：' + str(data.get('error_msg') or '平台未提供原因') + '；页 ' + str(payload.get('page_number', 0)) + '；范围 ' + str(payload.get('start_time', payload.get('start_ts'))) + '-' + str(payload.get('end_time', payload.get('end_ts'))))
            return data

        job.step, job.progress = f"查询近 {date_range['months']} 个日历月实际可查费用", 45
        payload = json.loads(request.post_data)
        payload.update(start_ts=actual_ts, end_ts=end_ts, time_type=24, columns_type=21,
                       need_query_last_cycle=False)
        payload.pop('last_start_ts', None)
        payload.pop('last_end_ts', None)
        summary_response = call(request, payload)
        summary = summary_response.get('result') or {}
        # 汇总放在 result.summary.spend.total.val（单位：分），币种在 result.currency。
        inner_summary = summary.get('summary') or {}
        spend_node = ((inner_summary.get('spend') or {}).get('total') or {}).get('val')
        if spend_node is None:
            spend_node = ((summary.get('reports_summary') or {}).get('ad_spend_all') or {}).get('val')
        if not isinstance(spend_node, (int, float)) or not summary.get('currency'):
            raise RuntimeError('报表缺少费用或币种，不能记为零')
        shop_total_minor = int(Decimal(str(spend_node)))
        page.get_by_text('商品数据报表', exact=True).click()
        if not _wait(page, runner, lambda: DETAIL in captured, 15):
            raise RuntimeError('未获得商品报表请求')
        detail_req, _ = captured[DETAIL]
        detail_payload = json.loads(detail_req.post_data)
        detail_payload.update(need_del_status_ad=True, list_id='', page_size=50)
        requested_spus = list(dict.fromkeys(str(value).strip() for value in (spus or []) if str(value).strip()))
        if spus is not None:
            if not requested_spus:
                raise RuntimeError('没有已验证的出单 SPU，跳过广告查询')
            detail_payload['specific_query_info'] = ' '.join(requested_spus)
        rows, pages = [], []
        window_start = actual_ts
        while window_start <= end_ts:
            window_end = min(end_ts, window_start + 30 * 86400000 - 1)
            detail_payload.update(start_time=window_start, end_time=window_end)
            window_rows = []
            for number in range(1, 1001):
                job.step, job.progress = f'读取商品广告明细第 {number} 页', 65
                detail_payload.update(page_number=number)
                data = call(detail_req, detail_payload)
                result = data.get('result') or {}
                batch = result.get('ads_detail') or []
                if not isinstance(batch, list):
                    raise RuntimeError('商品报表结构不符合已验证契约')
                if requested_spus:
                    unexpected = [str(row.get('spu_id') or '') for row in batch
                                  if str(row.get('spu_id') or '') not in requested_spus]
                    if unexpected:
                        raise RuntimeError('广告接口返回了请求 SPU 以外的商品，停止匹配以防串入无关费用')
                window_rows.extend(batch)
                pages.append({'start_ts': window_start, 'end_ts': window_end, 'response': data})
                if data.get('has_more') is False:
                    if data.get('total') is None or len(window_rows) != int(data['total']):
                        raise RuntimeError('商品报表条数不完整')
                    break
                if not batch:
                    raise RuntimeError('商品报表分页未完成')
            else:
                raise RuntimeError('商品报表超过分页上限')
            rows.extend({'window_start': datetime.fromtimestamp(window_start / 1000, TZ).isoformat(),
                         'window_end': datetime.fromtimestamp(window_end / 1000, TZ).isoformat(),
                         'record': row} for row in window_rows)
            window_start = window_end + 1
        amounts = []
        for item in rows:
            metric = (((item['record'].get('summary') or {}).get('spend') or {}).get('total') or {})
            if metric.get('val') is not None:
                amounts.append(int(Decimal(str(metric['val']))))
        detail_minor = sum(amounts)
        if requested_spus:
            # 只采集已出单 SPU：合计按匹配商品统计，店铺总费用仅作对照，不参与核对。
            total_minor = detail_minor
            reconciled = len(amounts) == len(rows)
        else:
            total_minor = shop_total_minor
            reconciled = len(amounts) == len(rows) and detail_minor == total_minor
        ads = dict(account_id=job.account_id, shop_name=shop, region='美国',
                   **date_range,
                   actual_start_at=datetime.fromtimestamp(actual_ts / 1000, TZ).isoformat(),
                   actual_end_at=datetime.fromtimestamp(end_ts / 1000, TZ).isoformat(),
                   actual_start=datetime.fromtimestamp(actual_ts / 1000, TZ).date().isoformat(),
                   actual_end=date_range['requested_end'], history_limited=actual_ts > requested_ts,
                   coverage_complete=actual_ts == requested_ts and reconciled,
                   currency=summary['currency'],
                   reconciled=reconciled, detail_spend_minor=detail_minor, difference_minor=total_minor-detail_minor,
                   total_spend_minor=total_minor, total_spend=str(Decimal(total_minor) / 100),
                   shop_total_spend_minor=shop_total_minor,
                   shop_total_spend=str(Decimal(shop_total_minor) / 100),
                   matched_only=bool(requested_spus),
                   requested_spus=requested_spus,
                   product_count=len(rows), rows=rows, product_id_mapping='待核实商品ID语义，未自动关联',
                   fetched_at=now.isoformat(timespec='seconds'),
                   source={'summary_request':payload, 'summary_response':summary_response,
                           'product_request':detail_payload, 'product_responses':pages})
        return {'ok': True, 'action':'ads', 'ads':ads,
                'message':f"美国广告费 {ads['currency']} {ads['total_spend']}；实际起点 {ads['actual_start']}"}
    except Exception as error:
        message = str(error) if isinstance(error, RuntimeError) else f'广告采集失败（{type(error).__name__}），请检查登录或重试'
        return {'ok':False, 'action':'ads', 'message':message}
    finally:
        if owns_context:
            if context is not None:
                context.close()
            if playwright is not None:
                playwright.stop()
