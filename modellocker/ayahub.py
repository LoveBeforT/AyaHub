"""AyaHub private Chinese workspace for ModelLocker."""

import fcntl
import hmac
import os
import shutil
import threading
import time
from collections import defaultdict
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import aya_jobs as jobs
from . import aya_catalog as catalog
from .auth import Limiter
from .fetch import FetchError


class Selection(BaseModel):
    source: str
    repo: str = Field(max_length=260)
    rev: str = ""
    files: list[str] = Field(default_factory=list, max_length=5000)


class Record(BaseModel):
    engine: str = Field(pattern="^(AyaCore|vLLM|SGLang|Strata|llama.cpp)$")
    status: str = Field(pattern="^(兼容|不兼容|部分兼容|待测)$")
    version: str = Field(max_length=128)
    gpu: str = Field(max_length=128)
    context: int = Field(ge=0, le=100000000)
    concurrency: int = Field(ge=1, le=100000)
    prefill: float = Field(ge=0, le=1e9)
    decode: float = Field(ge=0, le=1e9)
    note: str = Field(max_length=500)


def create_app() -> FastAPI:
    data = jobs.DATA
    data.mkdir(exist_ok=True)
    (data / "jobs").mkdir(exist_ok=True)
    password = (data / "password").read_text().strip().encode()
    if len(password) < 16:
        raise RuntimeError("Set a private password of at least 16 bytes")
    limiter = Limiter()
    mutex = threading.Lock()
    scan_lock = threading.RLock()
    cache = None
    snapshot = None
    assets = Path(__file__).parent

    def guard(request: Request, auth: HTTPBasicCredentials = Depends(HTTPBasic())):
        ip = request.client.host
        if limiter.blocked(ip):
            raise HTTPException(429, "请稍后再试")
        if auth.username != "ayahub" or not hmac.compare_digest(
            auth.password.encode(), password
        ):
            limiter.fail(ip)
            raise HTTPException(401, "登录失败", headers={"WWW-Authenticate": "Basic"})
        if request.method == "POST" and request.headers.get("x-ayahub") != "1":
            raise HTTPException(403, "请求来源无效")

    app = FastAPI(
        dependencies=[Depends(guard)], docs_url=None, redoc_url=None, openapi_url=None
    )
    app.mount("/static", StaticFiles(directory=assets / "static"))

    @app.middleware("http")
    async def protect(request: Request, call_next):
        reply = await call_next(request)
        reply.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'"
        )
        reply.headers["Cache-Control"] = "no-store"
        return reply

    @app.get("/")
    def home():
        return FileResponse(assets / "templates/ayahub.html")

    def inventory(refresh=False):
        nonlocal cache, snapshot
        # Compare file stats without parsing tensor headers on each navigation.
        with scan_lock:
            current = catalog.fingerprint(jobs.ROOT, jobs.ARCHIVE)
            if refresh or cache is None or current != snapshot:
                items = catalog.scan(jobs.ROOT, jobs.ARCHIVE)
                cache = {m["id"]: m for m in items}
                snapshot = current
            return cache

    def model(key):
        current = inventory()
        if key not in current:
            raise HTTPException(404, "未找到模型，请重新扫描")
        return current[key]

    @app.get("/api/models")
    def models(refresh: bool = False):
        hashes = jobs.read(data / "hashes.json", {})
        refs = jobs.read(data / "mounts.json", {})
        records = jobs.read(data / "records.json", {})
        seen = defaultdict(list)
        items = []
        for key, item in inventory(refresh).items():
            row = dict(item, **records.get(key, {}))
            row["files"] = [dict(f, sha=hashes.get(f["sig"])) for f in item["files"]]
            if row["source"] == "archive":
                release = Path(*Path(item["folder"]).parts[:2])
                manifest = jobs.read(jobs.ARCHIVE / release / ".verified.json", {})
                if manifest and len(release.parts) == 2:
                    row["snapshot"] = catalog.signature(jobs.ARCHIVE / release / ".verified.json")
                    row["file_count"] = len(manifest.get("files", {}))
                row["revision"] = manifest.get("rev")
                row["repo"] = manifest.get("repo")
                for f in row["files"]:
                    rel = str((Path(item["folder"]) / f["name"]).relative_to(release))
                    expected = manifest.get("files", {}).get(rel, {}).get("sha")
                    if expected and f["sha"] and expected != f["sha"]:
                        row["issues"] = row["issues"] + ["归档校验不匹配"]
                    f["expected"] = expected
            for f in row["files"]:
                if f["sha"]:
                    seen[f["sha"]].append(str(Path(row["folder"]) / f["name"]))
            directory = (
                Path("AyaHub" if item["source"] == "archive" else ".") / item["folder"]
            )
            paths = [directory / f["name"] for f in row["files"]]
            row["used"] = sorted(
                {
                    c
                    for p, cs in refs.items()
                    if any(x.is_relative_to(p) for x in paths)
                    for c in cs
                }
            )
            items.append(row)
        disk = shutil.disk_usage(jobs.ROOT)
        return dict(
            items=items,
            total=disk.total,
            free=disk.free,
            duplicates=[v for v in seen.values() if len(v) > 1],
            dagu=os.getenv("AYAHUB_DAGU_URL", ""),
            managed=jobs.ARCHIVE.exists(),
        )

    @app.post("/api/models/{key}/delete")
    def delete_model(key: str, confirmation: dict[str, str]):
        with mutex, scan_lock, (data / "worker.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise HTTPException(409, "任务执行中，请稍后再试")
            item = model(key)
            family = item["family"]
            if item["source"] != "archive" or len(Path(family).parts) != 2:
                raise HTTPException(403, "只能删除 AyaHub 下载的快照")
            folder = jobs.ARCHIVE / family
            marker = folder / ".verified.json"
            conflict = HTTPException(409, "快照已变化或包含其他文件，请重新扫描并检查目录")
            if (
                folder.parent.is_symlink()
                or folder.is_symlink()
                or marker.is_symlink()
                or not marker.is_file()
                or confirmation.get("snapshot") != catalog.signature(marker)
            ):
                raise conflict
            manifest = jobs.read(marker)
            try:
                destination = jobs.destination(manifest)
            except (KeyError, TypeError, AttributeError):
                raise conflict
            if destination != folder:
                raise conflict
            expected = set(manifest["files"]) | {marker.name}
            actual = set()
            for path in folder.rglob("*"):
                if path.is_symlink():
                    raise conflict
                if not path.is_dir():
                    actual.add(str(path.relative_to(folder)))
            if actual != expected:
                raise conflict

            mounts = data / "mounts.json"
            if not mounts.exists() or time.time() - mounts.stat().st_mtime > 90:
                raise HTTPException(409, "容器挂载信息未更新，请检查调度服务")
            target = Path("AyaHub") / family
            for mount, containers in jobs.read(mounts).items():
                if containers and (target.is_relative_to(mount) or Path(mount).is_relative_to(target)):
                    raise HTTPException(409, "容器仍挂载此快照，请先解除挂载")

            removed = {k for k, row in inventory().items()
                       if row["source"] == "archive" and row["family"] == family}
            records = jobs.read(data / "records.json", {})
            for k in removed:
                records.pop(k, None)
            for row in records.values():
                if "related" in row:
                    row["related"] = [k for k in row["related"] if k not in removed]
            jobs.fetch.remove_tree(folder)
            jobs.write(data / "records.json", records)
            return {"deleted": len(removed)}

    @app.post("/api/models/{key}/record")
    def record(key: str, entry: Record):
        with mutex:
            model(key)
            db = jobs.read(data / "records.json", {})
            db.setdefault(key, {}).setdefault("history", []).insert(
                0, dict(entry.model_dump(), time=time.time())
            )
            jobs.write(data / "records.json", db)
        return {"saved": True}

    @app.post("/api/models/{key}/links")
    def links(key: str, ids: list[str]):
        with mutex:
            if model(key)["role"] != "主模型" or any(
                model(k)["role"] == "主模型" for k in ids
            ):
                raise HTTPException(400, "请选择辅助文件")
            db = jobs.read(data / "records.json", {})
            db.setdefault(key, {})["related"] = sorted(set(ids))
            jobs.write(data / "records.json", db)
        return {"saved": True}

    @app.post("/api/hash")
    def check(ids: list[str]):
        paths = [
            (m["source"], str(Path(m["folder"]) / f["name"]))
            for key in ids
            for m in [model(key)]
            for f in m["files"]
        ]
        if not paths:
            raise HTTPException(400, "请选择模型")
        return {"id": jobs.submit(dict(kind="hash", paths=paths))}

    @app.post("/api/preview")
    def preview(req: Selection):
        try:
            return jobs.listing(req.source, req.repo)
        except (ValueError, FetchError) as e:
            raise HTTPException(400, str(e)[:180])
        except Exception as e:
            raise HTTPException(
                502, f"读取仓库失败，请检查网络和仓库名 ({type(e).__name__})"
            )

    @app.post("/api/download")
    def download(req: Selection):
        listing = preview(req)
        if (
            not req.files
            or req.rev != listing["rev"]
            or not set(req.files) <= listing["files"].keys()
        ):
            raise HTTPException(409, "请选择文件或刷新版本")
        listing["files"] = {k: listing["files"][k] for k in req.files}
        return {"id": jobs.submit(dict(listing, kind="download"))}

    @app.get("/api/jobs")
    def tasks():
        rows = []
        for path in (data / "jobs").iterdir():
            if not jobs.JOB.fullmatch(path.name):
                continue
            job = jobs.read(path)
            files = job.pop("files", {})
            job.pop("paths", None)
            job["total"] = sum(f["size"] for f in files.values())
            stage = jobs.ARCHIVE / ".partial" / path.name
            job["bytes"] = (
                job["total"]
                if job["state"] == "done"
                else (
                    sum(p.stat().st_size for p in stage.rglob("*") if p.is_file())
                    if stage.exists()
                    else 0
                )
            )
            rows.append(job)
            if job["state"] == "running":
                with (data / "worker.lock").open("a") as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        job.update(state="failed", error="工作进程已退出，请恢复任务")
                    except BlockingIOError:
                        pass
        return sorted(rows, key=lambda x: x["created"], reverse=True)

    @app.post("/api/jobs/{key}/{action}")
    def control(key: str, action: str):
        if not jobs.JOB.fullmatch(key) or not (data / "jobs" / key).is_file():
            raise HTTPException(404)
        path = data / "jobs" / key
        pause = data / (key + ".pause")
        with mutex:
            job = jobs.read(path)
            if action == "pause" and job["state"] in ("queued", "running"):
                pause.touch()
            elif action == "resume" and job["state"] != "done":
                with (data / "worker.lock").open("a") as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        raise HTTPException(409, "任务执行中，请等待暂停完成")
                    pause.unlink(missing_ok=True)
                    job.update(state="queued", error="", created=time.time())
                    jobs.write(path, job)
            else:
                raise HTTPException(409, "当前状态不可操作")
        return {"ok": True}

    return app
