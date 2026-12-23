"""四步业务链路后台编排。

① 基础数据：订单 → 对账中心（同一店铺登录态内串行完成）
② 广告推广费：订单 SKU → SPU → 按已出单 SPU 查广告
③ 物流头程：对账 PO → 店小秘 XM → 发货平台头程金额
④ 数据结算：汇总各阶段数据

每一步独立记状态：某一步失败只停在该步，已落库的数据保留，人工处理后可以重跑。
"""

from __future__ import annotations

import copy
import random
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

STEPS = (
    ("temu", "① 基础数据 + ② 广告推广费"),
    ("dxm", "③ 店小秘单号对齐"),
    ("freight", "③ 头程金额查询"),
    ("report", "④ 数据结算"),
)

FINAL_STATES = {"done", "partial", "failed", "skipped"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Pipeline:
    def __init__(
        self,
        *,
        store: Any,
        runner: Any,
        dxm: Any,
        submit_freight: Callable[[dict[str, Any]], dict[str, Any]],
        on_done: Callable[[str, dict[str, Any]], None],
        dxm_on_done: Callable[[str, dict[str, Any]], None],
    ) -> None:
        self.store = store
        self.runner = runner
        self.dxm = dxm
        self.submit_freight = submit_freight
        self.on_done = on_done
        self.dxm_on_done = dxm_on_done
        self._lock = threading.Lock()
        self._execution_lock = threading.Lock()
        self._state = store.settings().get("pipeline_last_result") or self._blank()

    def _blank(self) -> dict[str, Any]:
        return {
            "run_id": "",
            "status": "idle",
            "stage": "",
            "message": "",
            "progress": 0,
            "accounts": [],
            "steps": {
                key: {"title": title, "status": "pending", "message": "", "progress": 0,
                      "started_at": "", "finished_at": ""}
                for key, title in STEPS
            },
            "logs": [],
            "started_at": "",
            "finished_at": "",
        }

    def state(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._state)

    # ---------- 对外入口 ----------

    def start(self, account_ids: list[str] | None = None, *, synchronous: bool = False,
              scheduled: bool = False) -> dict[str, Any]:
        accounts = self.store.list_accounts()
        wanted = [str(value) for value in (account_ids or []) if str(value)]
        if wanted:
            accounts = [item for item in accounts if item["id"] in wanted]
        if not accounts:
            raise ValueError("没有可执行的店铺")
        with self._lock:
            if not self._execution_lock.acquire(blocking=False):
                raise RuntimeError("全流程正在运行，等当前任务结束")
            self._state = {
                **self._blank(),
                "run_id": uuid.uuid4().hex,
                "status": "running",
                "stage": "temu",
                "message": "准备开始",
                "started_at": _now(),
                "accounts": [
                    {
                        "id": item["id"],
                        "name": item.get("shop_name") or item.get("alias") or f"尾号 {item.get('phone_tail') or ''}",
                        "status": "pending",
                        "stage": "",
                        "message": "",
                        "steps": [],
                        "started_at": "",
                        "finished_at": "",
                    }
                    for item in accounts
                ],
            }
            run_id = self._state["run_id"]
            payload = [{"id": item["id"], "name": item.get("shop_name") or item.get("alias") or ""} for item in accounts]
            self._state["steps"]["temu"].update(status="running", started_at=_now())
        try:
            if scheduled:
                day = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
                self.store.save_settings({"pipeline_last_scheduled_day": day})
            if not synchronous:
                threading.Thread(
                    target=self._run,
                    args=(run_id, payload),
                    name=f"pipeline-{run_id[:8]}",
                    daemon=True,
                ).start()
        except Exception:
            self._execution_lock.release()
            self._update(status="failed", finished_at=_now(), message="全流程启动失败")
            raise
        if synchronous:
            self._run(run_id, payload)
        return self.state()

    # ---------- 状态写入 ----------

    def _update(self, **fields: Any) -> None:
        with self._lock:
            self._state.update(fields)

    def _log(self, message: str) -> None:
        with self._lock:
            logs = self._state["logs"]
            logs.append({"at": _now(), "message": message})
            del logs[:-200]

    def _step(self, key: str, **fields: Any) -> None:
        with self._lock:
            step = self._state["steps"].get(key)
            if step is not None:
                if fields.get("status") == "running" and not step["started_at"]:
                    fields["started_at"] = _now()
                elif fields.get("status") in FINAL_STATES | {"waiting"}:
                    fields["finished_at"] = _now()
                step.update({name: value for name, value in fields.items() if value is not None})

    def _account(self, account_id: str, **fields: Any) -> None:
        with self._lock:
            for item in self._state["accounts"]:
                if item["id"] == account_id:
                    item.update({name: value for name, value in fields.items() if value is not None})
                    break

    # ---------- 主流程 ----------

    def _run(self, run_id: str, accounts: list[dict[str, Any]]) -> None:
        try:
            self._run_temu(accounts)
            self._run_dxm(accounts)
            self._run_freight(accounts)
            report = self._run_report(accounts)
            steps = self.state()["steps"]
            failed = [key for key, step in steps.items() if step["status"] == "failed"]
            partial = [key for key, step in steps.items() if step["status"] in {"partial", "waiting"}]
            status = "failed" if failed else "partial" if partial else "completed"
            message = str(report or "")
            self._update(
                status=status,
                stage="",
                progress=100,
                message=message,
                finished_at=_now(),
            )
            self._log(f"全流程结束：{message}")
        except BaseException as error:  # noqa: BLE001 - 后台线程必须收口
            message = f"全流程中断（{type(error).__name__}）：{error}"
            self._update(status="failed", stage="", message=message, finished_at=_now())
            self._log(message)
        finally:
            try:
                self.store.save_settings({"pipeline_last_result": self.state()})
            finally:
                self._execution_lock.release()

    def _run_temu(self, accounts: list[dict[str, Any]]) -> None:
        total = max(1, len(accounts))
        finished = 0
        waiting_count = 0
        partial_count = 0
        rotation = self.store.settings().get("rotation") or {}
        for index, account in enumerate(accounts):
            if index:
                gap_min = float(rotation.get("gap_min_seconds", 40))
                gap_max = max(gap_min, float(rotation.get("gap_max_seconds", 90)))
                gap = random.uniform(gap_min, gap_max)
                self._update(message=f"等待 {int(gap)} 秒后切换下一个账号")
                time.sleep(gap)
            self._account(account["id"], status="running", stage="① 基础数据", started_at=_now())
            workflow_id = self.store.create_temu_workflow(account["id"])
            workflow_steps: list[dict[str, Any]] = []
            self._update(
                stage="temu",
                message=f"正在采集 {account['name']}（{index + 1}/{total}）",
            )
            self._log(f"开始 {account['name']}：订单 → 对账 → SKU/SPU → 广告")
            try:
                result = self.runner.run_sync_temu_workflow(account["id"], self.on_done)
                workflow_steps.extend(result.get("stages") or [])
                if result.get("need_login") and rotation.get("auto_relogin", True):
                    credentials = self.store.get_credentials(account["id"]) or {}
                    self._account(account["id"], stage="重新登录")
                    self.store.update_temu_workflow(
                        workflow_id, status="running", current_step="login", steps=workflow_steps,
                    )
                    if credentials.get("phone") and credentials.get("password"):
                        login = self.runner.run_sync_login(account["id"], credentials, self.on_done)
                    else:
                        login = {"ok": False, "need_login": True, "message": "缺少账号密码"}
                    if not login.get("ok") and "验证码" in str(login.get("message") or ""):
                        login = {**login, "waiting_human": True}
                    workflow_steps.append({
                        "step": "login", "status": "succeeded" if login.get("ok") else
                        "waiting_human" if login.get("waiting_human") or login.get("need_login") else "failed",
                        "message": str(login.get("message") or ""), "at": _now(),
                    })
                    if login.get("ok"):
                        result = self.runner.run_sync_temu_workflow(account["id"], self.on_done)
                        workflow_steps.extend(result.get("stages") or [])
                    else:
                        result = login
            except BaseException as error:  # noqa: BLE001
                result = {"ok": False, "message": f"{type(error).__name__}: {error}"}
            ok = bool(result.get("ok"))
            waiting = bool(result.get("need_login") or result.get("waiting_human"))
            message = str(result.get("message") or ("完成" if ok else "未完成"))
            status = "done" if ok else "waiting" if waiting else "partial" if result.get("partial") else "failed"
            waiting_count += int(status == "waiting")
            partial_count += int(status == "partial")
            self.store.update_temu_workflow(
                workflow_id, status="completed" if ok else "waiting_human" if waiting else status,
                current_step="", steps=workflow_steps, error="" if ok else message,
            )
            self._account(
                account["id"],
                status=status,
                stage="",
                message=message,
                steps=workflow_steps,
                finished_at=_now(),
            )
            if ok:
                finished += 1
            self._log(f"{account['name']}：{message}")
            self._step(
                "temu",
                progress=int(100 * (index + 1) / total),
                message=f"{index + 1}/{total} 家店铺已处理",
            )
        if finished == total:
            self._step("temu", status="done")
        elif finished or partial_count:
            self._step("temu", status="partial", message=f"{finished}/{total} 家店铺完成")
        elif waiting_count == total:
            self._step("temu", status="waiting", message="店铺等待人工登录验证")
        else:
            self._step("temu", status="failed", message="所有店铺都没能完成采集")

    def _run_dxm(self, accounts: list[dict[str, Any]]) -> None:
        self._update(stage="dxm", message="准备对齐店小秘单号", progress=45)
        self._step("dxm", status="running", progress=5)
        dxm_accounts = self.store.list_dxm_accounts()
        mapped = {str(pair.get("po") or "").strip() for pair in self.store.list_dxm_pairs()
                  if str(pair.get("xm") or "").strip()}
        pos = sorted(self._order_pos(accounts) - mapped)
        if not pos:
            self._step("dxm", status="done", progress=100, message="没有待对齐的 PO 单号")
            return
        if not dxm_accounts:
            self._step("dxm", status="partial", progress=100, message=f"没有绑定店小秘账号，{len(pos)} 个 PO 待对齐")
            return
        self._log(f"待对齐 PO {len(pos)} 个，店小秘账号 {len(dxm_accounts)} 个")
        remaining = set(pos)
        ok_count = 0
        for index, account in enumerate(dxm_accounts):
            if not remaining:
                break
            label = account.get("label") or account.get("username") or account["id"][:8]
            self._update(message=f"店小秘对齐：{label}")
            self._step("dxm", progress=int(5 + 90 * index / max(1, len(dxm_accounts))))
            result = self._align(account["id"], sorted(remaining))
            if result.get("ok"):
                ok_count += 1
            mapped_now = {str(pair.get("po") or "").strip() for pair in self.store.list_dxm_pairs()
                          if str(pair.get("xm") or "").strip()}
            remaining -= mapped_now
            self._log(f"店小秘 {label}：{result.get('message') or ('完成' if result.get('ok') else '未完成')}")
        if not remaining:
            self._step("dxm", status="done", progress=100, message=f"{len(pos)} 个 PO 已全部对齐")
        elif ok_count or len(remaining) < len(pos):
            self._step("dxm", status="partial", progress=100,
                       message=f"仍有 {len(remaining)} 个 PO 没找到 XM")
        else:
            self._step("dxm", status="failed", progress=100, message="店小秘对齐没有完成")

    def _order_pos(self, accounts: list[dict[str, Any]]) -> set[str]:
        pos: set[str] = set()
        for account in accounts:
            snapshot = self.store.latest_snapshot(account["id"], "orders") or {}
            for item in ((snapshot.get("payload") or {}).get("items") or []):
                po = str((item or {}).get("parent_order_sn") or "").strip()
                if po:
                    pos.add(po)
        return pos

    def _run_freight(self, accounts: list[dict[str, Any]]) -> None:
        self._update(stage="freight", message="准备查询头程金额", progress=60)
        self._step("freight", status="running", progress=5)
        pos = self._order_pos(accounts)
        pairs = [pair for pair in self.store.list_dxm_pairs()
                 if str(pair.get("po") or "").strip() in pos and str(pair.get("xm") or "").strip()]
        missing = pos - {str(pair["po"]).strip() for pair in pairs}
        xms = sorted({str(pair["xm"]).strip() for pair in pairs})
        if not xms:
            self._step("freight", status="partial" if missing else "done", progress=100,
                       message=f"{len(missing)} 个 PO 缺少 XM，先对齐店小秘" if missing else "没有待查询的 PO")
            return
        try:
            started = self.submit_freight({"xms": xms, "missing_only": True})
        except BaseException as error:  # noqa: BLE001 - 平台未绑定等情况不中断后续结算
            self._step("freight", status="failed", progress=100,
                       message=f"头程任务提交失败：{getattr(error, 'detail', error)}")
            return
        run_id = str(started.get("run_id") or "")
        if not run_id:
            state = str(started.get("status") or "")
            self._step("freight", status=("partial" if missing else "done") if state == "noop" else "failed",
                       progress=100, message=(f"已对齐头程无需重复查询，{len(missing)} 个 PO 缺少 XM" if missing
                                              else "头程都已存在，无需重复查询") if state == "noop" else "头程任务未启动")
            return
        self._log(f"头程任务已提交：{len(xms)} 个 XM")
        result = self._wait_freight(run_id)
        status = str((result or {}).get("status") or "")
        details = (result or {}).get("details") or {}
        found = len(details.get("states") or {})
        message = f"头程任务 {status or '未完成'}，涉及 {found} 个 XM"
        if missing:
            message += f"，{len(missing)} 个 PO 缺少 XM"
        self._step(
            "freight",
            status="done" if status == "succeeded" and not missing else "partial" if status in {"succeeded", "partial"} else "failed",
            progress=100,
            message=message,
        )
        self._log(message)

    def _run_report(self, accounts: list[dict[str, Any]]) -> str:
        self._update(stage="report", message="正在汇总数据结算", progress=90)
        self._step("report", status="running", progress=30)
        report = self.store.settlement_report([item["id"] for item in accounts])
        totals = report.get("totals") or {}
        message = (
            f"{len(report.get('stores') or [])} 家店铺，"
            f"销售回款 {totals.get('sales_payback', 0):.2f}，"
            f"预估净额 {totals.get('net_amount', 0):.2f}"
        )
        self._step("report", status="done", progress=100, message=message)
        return message

    # ---------- 子任务等待 ----------

    def _align(self, account_id: str, pos: list[str], timeout: float = 1800.0) -> dict[str, Any]:
        event = threading.Event()
        box: list[dict[str, Any]] = []

        def done(aid: str, result: dict[str, Any]) -> None:
            try:
                self.dxm_on_done(aid, result)
            except BaseException:  # noqa: BLE001 - 落库失败不影响流程判断
                pass
            box.append(result)
            event.set()

        try:
            self.dxm.run_align(account_id, pos, done)
        except RuntimeError as error:
            return {"ok": False, "message": str(error)}
        if not event.wait(timeout):
            return {"ok": False, "message": "店小秘对齐超时，等待人工接管"}
        return box[0] if box else {"ok": False, "message": "店小秘对齐没有返回结果"}

    def _wait_freight(self, run_id: str, timeout: float = 3600.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            record = self.store.freight_run(run_id) or {}
            status = str(record.get("status") or "")
            if status and status not in {"queued", "running"}:
                return record
            self._update(message="头程查询进行中…")
            time.sleep(5)
        return {"status": "timeout", "details": {}}
