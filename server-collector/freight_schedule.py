"""北京时间凌晨头程初始化及缺失补抓。"""
from __future__ import annotations

import calendar
import json
import threading
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

BEIJING = timezone(timedelta(hours=8))


def three_month_window(now: datetime) -> tuple[str, str]:
    today = now.astimezone(BEIJING).date()
    month_index = today.year * 12 + today.month - 1 - 3
    year, month = divmod(month_index, 12)
    month += 1
    start = today.replace(year=year, month=month,
                          day=min(today.day, calendar.monthrange(year, month)[1]))
    return start.isoformat(), today.isoformat()


class FreightSchedule:
    def __init__(self, store: Any, submit: Callable[..., dict[str, Any]]) -> None:
        self.store = store
        self.submit = submit
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        if self.thread is None:
            self.thread = threading.Thread(target=self._loop, name="freight-schedule", daemon=True)
            self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=5)

    def _loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.tick(datetime.now(BEIJING))
            except Exception as error:
                # 错误持久化，下一次检查可以重试，不伪装成成功。
                self._save("error", {"message": str(error), "at": datetime.now(BEIJING).isoformat()})
            self.stop_event.wait(30)

    def _save(self, key: str, value: Any) -> None:
        with closing(self.store._connect()) as conn, conn:
            conn.execute("INSERT INTO freight_schedule(key,value) VALUES (?,?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (key, json.dumps(value, ensure_ascii=False)))

    def _load(self, key: str, default: Any = None) -> Any:
        with closing(self.store._connect()) as conn, conn:
            row = conn.execute("SELECT value FROM freight_schedule WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def tick(self, now: datetime) -> None:
        now = now.astimezone(BEIJING)
        # 全局运行任务由提交层互斥；调度日键另行原子认领，避免多进程同日重复。
        if not 4 <= now.hour < 6:
            return
        day = now.date().isoformat()
        accounts = sorted(a["platform"] for a in self.store.list_freight_accounts())
        if not accounts:
            return
        initialized = self._load("initialized", {})
        if isinstance(initialized, list):
            initialized = {"platforms": initialized}
        initialize = sorted(initialized.get("platforms", [])) != accounts
        with closing(self.store._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT value FROM freight_schedule WHERE key='claimed_day'").fetchone()
            if row and json.loads(row["value"]) == day:
                return
            conn.execute("INSERT INTO freight_schedule(key,value) VALUES ('claimed_day',?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(day),))
        date_from, date_to = three_month_window(now)
        payload = {"date_from": date_from, "date_to": date_to,
                   "timezone": "Asia/Shanghai", "missing_only": True,
                   "initialize": initialize,
                   "xms": [] if initialize else sorted({str(p.get("xm") or "").strip()
                                                        for p in self.store.list_dxm_pairs()
                                                        if str(p.get("xm") or "").strip()}),
                   "source": "daily"}
        try:
            result = self.submit(payload)
            self._save("last_submission", {"at": now.isoformat(), "accounts": accounts,
                                           "initialize": initialize, "result": result})
            self._save("error", None)
        except Exception as error:
            # 忙碌当日不算完成；在窗口内重新尝试，跨窗口则留待次日。
            with closing(self.store._connect()) as conn, conn:
                conn.execute("DELETE FROM freight_schedule WHERE key='claimed_day' AND value=?",
                             (json.dumps(day),))
            raise error

    def _latest_task(self) -> dict[str, Any] | None:
        with closing(self.store._connect()) as conn:
            row = conn.execute("SELECT id,status,started_at,finished_at,details FROM freight_runs "
                               "ORDER BY started_at DESC,rowid DESC LIMIT 1").fetchone()
        if not row:
            return None
        result = dict(row)
        result["details"] = json.loads(result["details"])
        return result

    def status(self) -> dict[str, Any]:
        now = datetime.now(BEIJING)
        next_at = now.replace(hour=4, minute=0, second=0, microsecond=0)
        if next_at <= now:
            next_at += timedelta(days=1)
        claimed = self._load("claimed_day")
        accounts = sorted(a["platform"] for a in self.store.list_freight_accounts())
        initialized = self._load("initialized", {})
        if isinstance(initialized, list):
            initialized = {"platforms": initialized}
        initialized_accounts = sorted(initialized.get("platforms", []))
        return {"timezone": "Asia/Shanghai", "window": "04:00–06:00",
                "missed_today": now.hour >= 6 and claimed != now.date().isoformat(),
                "initialization_complete": bool(accounts) and initialized_accounts == accounts,
                "initialization_range": {"date_from": initialized.get("date_from"), "date_to": initialized.get("date_to")},
                "next_planned_at": next_at.isoformat(),
                "current_window_open": 4 <= now.hour < 6,
                "latest_task": self._latest_task(),
                "initialized_accounts": initialized_accounts,
                "last_submission": self._load("last_submission"),
                "last_error": self._load("error"),
                "running": bool(self.thread and self.thread.is_alive())}
