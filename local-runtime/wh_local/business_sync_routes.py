"""业务数据同步 HTTP 路由：系统设置 →「数据迁移」里的「采集品与业务数据迁移」区块使用。

与整机迁移的区别：这里逐行合并业务表与采集品记录，并还原图片素材，
导入后不需要重启；账号密码等凭证不随包走。
"""
from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse

from . import business_sync

#: 采集品图片会随包迁移，体积可能到数 GB；这里挡的是误选整机迁移包。
MAX_UPLOAD_BYTES = 8 * 1024 * 1024 * 1024


def _public_job(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_id": job["job_id"],
        "kind": job["kind"],
        "state": job["state"],
        "phase": job["phase"],
        "done": job["done"],
        "total": job["total"],
        "message": job["message"],
        "result": job["result"],
    }


def create_business_sync_router(
    data_dir: Path,
    db_path: Path | None,
    sessions: Any,
) -> APIRouter:
    router = APIRouter(prefix="/api/business-sync", tags=["business-sync"])
    jobs = business_sync.SyncJobs(data_dir, db_path)

    def require_session(authorization: str | None = Header(default=None)) -> Any:
        token = ""
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization[len("bearer ") :].strip()
        if not token:
            raise HTTPException(status_code=401, detail="missing bearer token")
        session = sessions.store.get_session(token)
        if session is None:
            raise HTTPException(status_code=401, detail="invalid bearer token")
        return session

    @router.get("/plan")
    def sync_plan(
        date_from: str | None = None,
        date_to: str | None = None,
        _session: Any = Depends(require_session),
    ) -> dict[str, Any]:
        if db_path is None:
            raise HTTPException(status_code=404, detail="当前环境没有本地数据库")
        try:
            return business_sync.collect_sync_plan(
                db_path,
                date_from,
                date_to,
                getattr(_session, "workspace_id", None),
            )
        except business_sync.SyncError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"读取同步清单失败：{exc}") from exc

    @router.post("/export")
    def start_export(
        date_from: str | None = None,
        date_to: str | None = None,
        _session: Any = Depends(require_session),
    ) -> dict[str, Any]:
        try:
            job = jobs.start_export(
                date_from,
                date_to,
                getattr(_session, "workspace_id", None),
            )
        except business_sync.SyncError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return _public_job(job)

    @router.get("/export/{job_id}")
    def export_status(job_id: str, _session: Any = Depends(require_session)) -> dict[str, Any]:
        job = jobs.get(job_id)
        if job is None or job["kind"] != "export":
            raise HTTPException(status_code=404, detail="业务数据导出任务不存在或已过期")
        return _public_job(job)

    @router.get("/export/{job_id}/download")
    def download_export(job_id: str) -> FileResponse:
        job = jobs.get(job_id)
        if job is None or job["kind"] != "export":
            raise HTTPException(status_code=404, detail="业务数据导出任务不存在或已过期")
        if job["state"] != "done":
            raise HTTPException(status_code=409, detail="业务数据包还没打包完")
        path = Path(str((job.get("result") or {}).get("path") or ""))
        if not path.is_file():
            raise HTTPException(status_code=404, detail="业务数据包已不存在，请重新导出")
        return FileResponse(path, media_type="application/zip", filename=path.name)

    @router.post("/import")
    async def start_import(
        archive: UploadFile = File(...),
        _session: Any = Depends(require_session),
    ) -> dict[str, Any]:
        upload_dir = data_dir / business_sync.UPLOAD_DIR_NAME
        upload_dir.mkdir(parents=True, exist_ok=True)
        for stale in upload_dir.glob(f"*{business_sync.ARCHIVE_SUFFIX}"):
            stale.unlink(missing_ok=True)
        target = upload_dir / f"{uuid.uuid4().hex}{business_sync.ARCHIVE_SUFFIX}"
        written = 0
        try:
            with open(target, "wb") as dst:
                while True:
                    chunk = await archive.read(1024 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > MAX_UPLOAD_BYTES:
                        raise HTTPException(
                            status_code=413,
                            detail="业务数据包超过 8GB 上限，请缩小日期范围后分批导出",
                        )
                    dst.write(chunk)
        except HTTPException:
            target.unlink(missing_ok=True)
            raise
        except OSError as exc:
            target.unlink(missing_ok=True)
            raise HTTPException(status_code=500, detail=f"同步包保存失败：{exc}") from exc
        try:
            job = jobs.start_import(
                target, getattr(_session, "workspace_id", None)
            )
        except RuntimeError as exc:
            target.unlink(missing_ok=True)
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return _public_job(job)

    @router.get("/import/{job_id}")
    def import_status(job_id: str, _session: Any = Depends(require_session)) -> dict[str, Any]:
        job = jobs.get(job_id)
        if job is None or job["kind"] != "import":
            raise HTTPException(status_code=404, detail="业务数据导入任务不存在或已过期")
        return _public_job(job)

    return router
