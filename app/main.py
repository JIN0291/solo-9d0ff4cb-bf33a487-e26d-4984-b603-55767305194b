"""FastAPI 入口：提交构建（全量/增量）、查询状态、下载产物、观察缓存。"""

from __future__ import annotations

import os

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse

from .builder import (
    BuildError,
    BuildRequestSpec,
    IncrementalBuilder,
    SourceFile,
)
from .models import (
    BuildRecord,
    BuildRequest,
    CacheEntry,
    FullBuildRequest,
    IncrementalBuildRequest,
)
from .sample import sample_request
from .storage import KeyedLocks, Store, safe_build_id, safe_rel_path

DATA_DIR = os.environ.get("DATA_DIR", "./data")
MAX_WORKERS = int(os.environ.get("BUILD_WORKERS", "4"))
CC = os.environ.get("CC", "gcc")

store = Store(DATA_DIR)
keyed_locks = KeyedLocks()
builder = IncrementalBuilder(
    store, keyed_locks, compiler=CC, max_workers=MAX_WORKERS
)

app = FastAPI(
    title="CI 增量编译 API",
    description=(
        "接收小型 C 工程的整份源码，按 GCC -I 目录顺序解析 include，"
        "以内容哈希做对象级增量编译；也支持基于一次成功构建的增量提交"
        "（base_build_id + 增改 files/changes + deleted_paths），派生快照以"
        "硬链接共享基准文件。并发构建各自使用提交时的源码快照，"
        "构建失败不会破坏已有缓存。"
    ),
    version="1.1.0",
)


def _field_provided(req: BuildRequest, name: str) -> bool:
    """调用方是否显式提供了某字段（别名传入也会登记为字段名）。"""
    return name in req.model_fields_set


def _to_spec(
    req: BuildRequest, path_base_id: str | None = None
) -> BuildRequestSpec:
    # 在请求阶段就拒绝非法路径，以 422 返回而不是留下一条 failed 构建。
    seen: set[str] = set()
    for f in req.files:
        rel = safe_rel_path(f.path)
        if rel in seen:
            raise HTTPException(status_code=422, detail=f"duplicate file: {rel}")
        seen.add(rel)
    for inc in req.include_dirs:
        try:
            safe_rel_path(inc)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    for dep in req.deleted_paths:
        try:
            safe_rel_path(dep)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    base_id = req.base_build_id or path_base_id
    incremental = bool(base_id)

    if not incremental and not req.files:
        raise HTTPException(
            status_code=422,
            detail=(
                "files must contain at least one file for a full build; "
                "for an incremental build provide base_build_id"
            ),
        )

    if incremental:
        try:
            base_id = safe_build_id(base_id)  # type: ignore[arg-type]
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        # 未显式提供的编译参数 -> None，构建时从基准记录继承。
        include_dirs = (
            list(req.include_dirs) if _field_provided(req, "include_dirs") else None
        )
        cflags = list(req.cflags) if _field_provided(req, "cflags") else None
        program_name = (
            req.program_name if _field_provided(req, "program_name") else None
        )
    else:
        include_dirs = list(req.include_dirs)
        cflags = list(req.cflags)
        program_name = req.program_name or "program"

    return BuildRequestSpec(
        files=[SourceFile(path=f.path, content=f.content) for f in req.files],
        include_dirs=include_dirs,
        cflags=cflags,
        program_name=program_name,
        base_build_id=base_id if incremental else None,
        deleted_paths=list(req.deleted_paths),
    )


def _load_record(build_id: str) -> dict:
    try:
        safe_build_id(build_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=f"unknown build: {build_id}") from exc
    record_path = store.build_record_path(build_id)
    if not record_path.is_file():
        raise HTTPException(status_code=404, detail=f"unknown build: {build_id}")
    return store.read_json(record_path)


@app.get("/", tags=["meta"])
def root() -> dict:
    return {
        "service": "ci-incremental-build-api",
        "docs": "/docs",
        "sample": "/api/sample",
        "endpoints": [
            "POST /api/builds                         (全量；带 base_build_id 即增量)",
            "POST /api/builds/incremental             (增量提交)",
            "POST /api/builds/{base_build_id}/incremental",
            "GET  /api/builds/{build_id}",
            "GET  /api/builds/{build_id}/download",
            "GET  /api/builds",
            "GET  /api/cache",
        ],
    }


@app.get("/health", tags=["meta"])
def health() -> dict:
    return {"status": "ok", "compiler": builder._compiler_signature}


@app.get("/api/sample", tags=["sample"], response_model=FullBuildRequest)
def get_sample() -> dict:
    """返回可直接 POST 到 /api/builds 的样例工程。"""
    return sample_request().model_dump(by_alias=False)


async def _submit_spec(spec: BuildRequestSpec, background: BackgroundTasks) -> dict:
    """预占构建；增量请求先同步预检，基准/合成错误直接落为 failed 记录。"""
    build_id = builder.prepare_build(spec)

    if spec.base_build_id:
        try:
            # 同步完成基准校验、参数继承与文件/目录冲突检查：
            # 不通过时返回 202 + status=failed 记录（error_code 区分原因），
            # 且绝不调度编译。
            builder.preflight_incremental(spec)
        except BuildError as exc:
            return builder.fail_before_compile(build_id, spec, exc)

        # 预检已补全继承参数，让立即返回的 running 记录就带最终参数。
        record_path = store.build_record_path(build_id)
        record = store.read_json(record_path)
        record["include_dirs"] = list(spec.include_dirs or [])
        record["cflags"] = list(spec.cflags or [])
        record["program_name"] = spec.program_name or "program"
        store.write_json_atomic(record_path, record)

    background.add_task(run_in_threadpool, _run_build, build_id, spec)
    return store.read_json(store.build_record_path(build_id))


@app.post(
    "/api/builds",
    response_model=BuildRecord,
    status_code=202,
    tags=["builds"],
)
async def submit_build(
    req: BuildRequest,
    background: BackgroundTasks,
    base_build_id: str | None = Query(
        default=None, description="也可用 query 形式指定增量基准号"
    ),
    base: str | None = Query(default=None, description="base_build_id 的简写别名"),
) -> dict:
    """提交构建：立即返回 build_id，编译在线程池中异步进行。

    请求体不带 base_build_id 时为全量提交（files 为整份工程）；
    带 base_build_id 时为增量提交，files/changes 仅为增改文件，
    deleted_paths 给出要删除的路径，其余文件硬链接共享基准快照。
    """
    try:
        spec = _to_spec(req, path_base_id=base_build_id or base)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return await _submit_spec(spec, background)


@app.post(
    "/api/builds/incremental",
    response_model=BuildRecord,
    status_code=202,
    tags=["builds"],
)
@app.post(
    "/api/builds/increment",
    response_model=BuildRecord,
    status_code=202,
    tags=["builds"],
)
@app.post(
    "/api/incremental-builds",
    response_model=BuildRecord,
    status_code=202,
    tags=["builds"],
)
@app.post(
    "/api/incremental",
    response_model=BuildRecord,
    status_code=202,
    tags=["builds"],
)
async def submit_incremental(
    req: IncrementalBuildRequest, background: BackgroundTasks
) -> dict:
    """增量提交的专用端点（规范字段：base_build_id/changes/deleted_paths）。"""
    try:
        spec = _to_spec(req)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return await _submit_spec(spec, background)


@app.post(
    "/api/builds/{base_build_id}/incremental",
    response_model=BuildRecord,
    status_code=202,
    tags=["builds"],
)
@app.post(
    "/api/builds/{base_build_id}/derive",
    response_model=BuildRecord,
    status_code=202,
    tags=["builds"],
)
@app.post(
    "/api/builds/{base_build_id}/changes",
    response_model=BuildRecord,
    status_code=202,
    tags=["builds"],
)
@app.post(
    "/api/builds/from/{base_build_id}",
    response_model=BuildRecord,
    status_code=202,
    tags=["builds"],
)
@app.post(
    "/api/builds/incremental/{base_build_id}",
    response_model=BuildRecord,
    status_code=202,
    tags=["builds"],
)
async def submit_incremental_for_base(
    base_build_id: str,
    background: BackgroundTasks,
    req: BuildRequest | None = None,
) -> dict:
    """基准号放在路径里的增量提交形式，请求体可省略或只放 changes/deletions。"""
    body = req or BuildRequest()
    try:
        spec = _to_spec(body, path_base_id=base_build_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return await _submit_spec(spec, background)


def _run_build(build_id: str, spec: BuildRequestSpec) -> None:
    """在线程池中执行构建，并把结果写回预先创建的构建目录。"""
    builder.build_in(build_id, spec)


@app.get("/api/builds", response_model=list[BuildRecord], tags=["builds"])
def list_builds() -> list[dict]:
    records = []
    for child in sorted(store.builds_dir.iterdir(), reverse=True):
        record_path = child / "record.json"
        if record_path.is_file():
            records.append(store.read_json(record_path))
    return records


@app.get("/api/builds/{build_id}", response_model=BuildRecord, tags=["builds"])
def get_build(build_id: str) -> dict:
    return _load_record(build_id)


@app.get("/api/builds/{build_id}/download", tags=["builds"])
def download_build(build_id: str) -> FileResponse:
    record = _load_record(build_id)
    if record["status"] != "succeeded":
        raise HTTPException(
            status_code=409,
            detail=f"build {build_id} is {record['status']}, no artifact available",
        )
    program = store.build_program_path(build_id)
    if not program.is_file():
        raise HTTPException(status_code=410, detail="artifact missing on disk")
    return FileResponse(
        program,
        filename=record.get("program_name") or "program",
        media_type="application/octet-stream",
    )


@app.get("/api/cache", response_model=list[CacheEntry], tags=["cache"])
def list_cache() -> list[dict]:
    entries = []
    for slot in sorted(store.objects_dir.iterdir()):
        meta_path = slot / "meta.json"
        if not meta_path.is_file():
            continue
        meta = store.read_json(meta_path)
        entries.append(
            {
                "cache_key": slot.name,
                "source": meta.get("source"),
                "source_sha256": meta.get("source_sha256"),
                "headers": meta.get("headers", []),
                "compiler": meta.get("compiler"),
                "cflags": meta.get("cflags", []),
            }
        )
    return entries
