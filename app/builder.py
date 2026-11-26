"""增量构建核心：快照、缓存键、对象复用与 GCC 调用。

支持两种提交：

* 全量（``base_build_id is None``）：请求中的全部文件写入本次私有快照；
* 增量派生（``base_build_id`` 指向一次 succeeded 构建）：以基准快照为底，
  未改动文件用硬链接共享基准磁盘内容（inode），只有增改文件写入新内容，
  删除路径不出现在派生快照中。每个派生构建拥有独立 ``src/`` 目录，
  因此并发派生互不可见、基准目录永不被写改。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from .scanner import IncludeResolver, IncludedFile, sha256_file
from .storage import KeyedLocks, Store, safe_build_id, safe_rel_path

# 记录结构版本；meta/缓存键算法变化时抬升，避免读到不兼容的旧缓存。
CACHE_FORMAT_VERSION = 1


@dataclass
class SourceFile:
    path: str
    content: str  # 文本源码；小型 C 工程，API 以 UTF-8 字符串接收


@dataclass
class BuildRequestSpec:
    files: list[SourceFile]
    # None 表示“请求未提供”：全量按 []/program 处理，增量从基准记录继承。
    include_dirs: list[str] | None = None
    cflags: list[str] | None = None
    program_name: str | None = None
    # 增量派生参数；base_build_id 为 None 时是全量提交。
    base_build_id: str | None = None
    deleted_paths: list[str] = field(default_factory=list)


@dataclass
class UnitResult:
    source: str
    status: str  # "compiled" | "reused" | "failed"
    cache_key: str
    object_path: str | None = None
    included_headers: list[str] = field(default_factory=list)
    error: str | None = None


class BuildError(Exception):
    """构建失败（校验、合成、编译或链接错误）。"""

    error_code = "build_error"


class BaseBuildError(BuildError):
    """增量基准不可用。"""


class BaseNotFoundError(BaseBuildError):
    error_code = "base_not_found"


class BaseNotSucceededError(BaseBuildError):
    error_code = "base_not_succeeded"


class BaseSourceMissingError(BaseBuildError):
    error_code = "base_source_missing"


class PathConflictError(BuildError):
    """合成快照中文件与目录路径冲突。"""

    error_code = "path_conflict"


class IncrementalBuilder:
    def __init__(
        self,
        store: Store,
        keyed_locks: KeyedLocks,
        compiler: str = "gcc",
        max_workers: int = 4,
    ) -> None:
        self.store = store
        self.locks = keyed_locks
        self.compiler = compiler
        self.max_workers = max_workers
        self._compiler_signature = self._probe_compiler()

    # ------------------------------------------------------------------ #
    # 编译器探测
    # ------------------------------------------------------------------ #
    def _probe_compiler(self) -> str:
        try:
            out = subprocess.run(
                [self.compiler, "--version"],
                check=True,
                capture_output=True,
                text=True,
                timeout=15,
            )
            return out.stdout.splitlines()[0].strip()
        except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover
            return f"unknown-compiler ({exc})"

    # ------------------------------------------------------------------ #
    # 入口
    # ------------------------------------------------------------------ #
    def prepare_build(self, spec: BuildRequestSpec) -> str:
        """预占构建目录并写入 running 占位记录，返回 build_id。"""
        build_id = uuid.uuid4().hex
        self.store.build_src_dir(build_id).mkdir(parents=True, exist_ok=True)
        self.store.build_work_dir(build_id).mkdir(parents=True, exist_ok=True)
        record = self._placeholder(build_id, spec)
        self._persist(record)
        return build_id

    def build(self, spec: BuildRequestSpec) -> dict:
        """一次性构建（内部自行分配 build_id）。"""
        build_id = self.prepare_build(spec)
        return self.build_in(build_id, spec)

    def _placeholder(self, build_id: str, spec: BuildRequestSpec) -> dict:
        return {
            "build_id": build_id,
            "status": "running",
            "compiler": self._compiler_signature,
            "include_dirs": list(spec.include_dirs or []),
            "cflags": list(spec.cflags or []),
            "program_name": spec.program_name or "program",
            "files": [],
            "units": [],
            "error": None,
            "error_code": None,
            "download_path": None,
            "base_build_id": spec.base_build_id,
            "incremental": bool(spec.base_build_id),
            "changes": None,
        }

    # ------------------------------------------------------------------ #
    # 增量基准解析与预检
    # ------------------------------------------------------------------ #
    def check_base(self, base_build_id: str) -> tuple[str, dict, Path]:
        """校验基准构建可用，返回 (安全 id, 基准记录, 基准 src 目录)。

        不可用时抛 BaseBuildError 子类——全部发生在任何编译动作之前。
        """
        try:
            base_id = safe_build_id(base_build_id)
        except ValueError as exc:
            raise BaseNotFoundError(str(exc)) from exc

        record_path = self.store.build_record_path(base_id)
        if not record_path.is_file():
            raise BaseNotFoundError(
                f"base build not found: {base_build_id}"
            )
        try:
            base_record = self.store.read_json(record_path)
        except (OSError, json.JSONDecodeError) as exc:
            raise BaseNotFoundError(
                f"base build record unreadable: {base_build_id}: {exc}"
            ) from exc

        if base_record.get("status") != "succeeded":
            raise BaseNotSucceededError(
                f"base build {base_id} is {base_record.get('status')!r}, "
                "only a succeeded build can be used as incremental base"
            )

        base_src = self.store.build_src_dir(base_id)
        if not base_src.is_dir():
            raise BaseSourceMissingError(
                f"base source snapshot is missing on disk: {base_id}"
            )

        # 完整性核对：基准记录里的每个文件都必须仍在其不可变快照中。
        missing: list[str] = []
        for f in base_record.get("files", []):
            rel = f.get("path") if isinstance(f, dict) else None
            if not rel:
                continue
            if not (base_src / rel).is_file():
                missing.append(rel)
        if missing:
            shown = ", ".join(missing[:5])
            more = f" (+{len(missing) - 5} more)" if len(missing) > 5 else ""
            raise BaseSourceMissingError(
                f"base build {base_id} is missing {len(missing)} source "
                f"file(s): {shown}{more}"
            )
        return base_id, base_record, base_src

    def resolve_incremental_spec(self, spec: BuildRequestSpec) -> dict:
        """校验基准并把缺省参数补成基准参数；返回基准记录。"""
        if not spec.base_build_id:
            return {}
        base_id, base_record, _ = self.check_base(spec.base_build_id)
        spec.base_build_id = base_id
        if spec.include_dirs is None:
            spec.include_dirs = list(base_record.get("include_dirs", []))
        if spec.cflags is None:
            spec.cflags = list(base_record.get("cflags", []))
        if not spec.program_name:
            spec.program_name = base_record.get("program_name") or "program"
        # 全量字段缺省值兜底。
        spec.include_dirs = list(spec.include_dirs)
        spec.cflags = list(spec.cflags)
        spec.program_name = spec.program_name or "program"
        return base_record

    def fail_before_compile(
        self, build_id: str, spec: BuildRequestSpec, exc: Exception
    ) -> dict:
        """把编译前失败落为 failed 记录并返回。"""
        record = self._placeholder(build_id, spec)
        record["status"] = "failed"
        record["error"] = str(exc)
        record["error_code"] = getattr(exc, "error_code", "build_error")
        self._persist(record)
        return record

    # ------------------------------------------------------------------ #
    # 主构建流程
    # ------------------------------------------------------------------ #
    def build_in(self, build_id: str, spec: BuildRequestSpec) -> dict:
        """在指定构建目录中执行构建，全程使用该目录内的源码快照。"""
        record = self._placeholder(build_id, spec)
        self._persist(record)

        try:
            if spec.base_build_id:
                # 基准缺失/不完整在此抛出，早于任何 GCC 调用。
                self.resolve_incremental_spec(spec)
                record["base_build_id"] = spec.base_build_id
                record["incremental"] = True
                record["include_dirs"] = list(spec.include_dirs or [])
                record["cflags"] = list(spec.cflags or [])
                record["program_name"] = spec.program_name or "program"
                self._persist(record)

            sources, change_summary = self._stage_sources(build_id, spec)
            if change_summary is not None:
                record["changes"] = change_summary
            src_dir = self.store.build_src_dir(build_id)
            resolver = IncludeResolver(src_dir, list(spec.include_dirs or []))

            # 每个编译单元独立计算缓存键并尝试复用；线程池提供构建间并发。
            with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                unit_futures = {
                    pool.submit(
                        self._process_unit, build_id, src_rel, resolver, spec
                    ): src_rel
                    for src_rel in sources
                }
                units: list[UnitResult] = []
                for future in unit_futures:
                    units.append(future.result())

            # 稳定顺序，便于阅读与测试。
            order = {s: i for i, s in enumerate(sources)}
            units.sort(key=lambda u: order[u.source])
            record["units"] = [self._unit_to_dict(u) for u in units]
            record["files"] = self._file_statuses(src_dir, sources, units)

            failed = next((u for u in units if u.status == "failed"), None)
            if failed is not None:
                raise BuildError(
                    f"compilation failed for {failed.source}: {failed.error}",
                    # 编译错误沿用 build_error 代码（单元内另有 error 明细）。
                )

            self._link(build_id, units, spec)
            record["status"] = "succeeded"
            record["error_code"] = None
            record["download_path"] = f"/api/builds/{build_id}/download"
        except BuildError as exc:
            record["status"] = "failed"
            record["error"] = str(exc)
            record["error_code"] = getattr(exc, "error_code", "build_error")
        except Exception as exc:  # 防御：任何意外都落盘为失败，不留 running
            record["status"] = "failed"
            record["error"] = f"internal error: {exc!r}"
            record["error_code"] = "internal_error"
        finally:
            self._persist(record)
        return record

    # ------------------------------------------------------------------ #
    # 快照：全量写入 / 增量硬链接派生
    # ------------------------------------------------------------------ #
    def _stage_sources(
        self, build_id: str, spec: BuildRequestSpec
    ) -> tuple[list[str], dict | None]:
        if spec.base_build_id:
            return self._derive_snapshot(build_id, spec)

        src_dir = self.store.build_src_dir(build_id)
        staged: dict[str, str] = {}
        for sf in spec.files:
            rel = safe_rel_path(sf.path)
            if rel in staged:
                raise BuildError(f"duplicate file in submission: {rel}")
            staged[rel] = sf.content

        sources: list[str] = []
        for rel, content in staged.items():
            dst = src_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(content, encoding="utf-8")
            if self._is_compilable(rel):
                sources.append(rel)
        if not sources:
            raise BuildError("no compilable source files (.c/.cc/.cpp/.cxx) submitted")
        return sorted(sources), None

    def _derive_snapshot(
        self, build_id: str, spec: BuildRequestSpec
    ) -> tuple[list[str], dict]:
        """从基准快照 CoW 派生：未改文件硬链接，增改文件写新 inode。"""
        plan = self._plan_derivation(spec)
        return self._materialize_derivation(build_id, plan)

    def preflight_incremental(self, spec: BuildRequestSpec) -> None:
        """提交时同步预检：基准可用 + 参数继承 + 合成冲突校验。

        成功返回 None；基准/合成有问题时抛 BuildError 子类（均在编译前）。
        """
        self.resolve_incremental_spec(spec)
        self._plan_derivation(spec)

    def _plan_derivation(self, spec: BuildRequestSpec) -> dict:
        """计算合成路径表并做冲突校验；不写派生目录。"""
        base_id, _, base_src = self.check_base(spec.base_build_id)  # type: ignore[arg-type]

        # 1) 规范化增改集合。
        changes: dict[str, str] = {}
        for sf in spec.files:
            rel = safe_rel_path(sf.path)
            if rel in changes:
                raise BuildError(f"duplicate file in submission: {rel}")
            changes[rel] = sf.content

        deletions: list[str] = []
        seen_del: set[str] = set()
        for raw in spec.deleted_paths:
            rel = safe_rel_path(raw)
            if rel not in seen_del:
                seen_del.add(rel)
                deletions.append(rel)

        # 2) 枚举基准快照中的全部文件（硬链接是普通文件，rglob 可见）。
        base_files: dict[str, Path] = {}
        for path in sorted(base_src.rglob("*")):
            if path.is_file():
                base_files[path.relative_to(base_src).as_posix()] = path

        def _is_deleted(rel: str) -> bool:
            for d in deletions:
                if rel == d or rel.startswith(d + "/"):
                    return True
            return False

        # 删除目标是否在基准中存在（精确文件或目录前缀），仅用于记录。
        deleted_present: list[str] = []
        deleted_missing: list[str] = []
        for d in deletions:
            if d in base_files or any(
                rel.startswith(d + "/") for rel in base_files
            ):
                deleted_present.append(d)
            else:
                deleted_missing.append(d)

        # 3) 合成最终路径表：("link", base_abs) 或 ("content", text)。
        final_files: dict[str, tuple[str, Path | str]] = {}
        for rel, abs_path in base_files.items():
            if not _is_deleted(rel):
                final_files[rel] = ("link", abs_path)
        for rel, content in changes.items():
            # 增改覆盖基准同名项：改为 content，落盘时写新 inode。
            final_files[rel] = ("content", content)

        # 4) 文件/目录冲突纯路径校验，必须在调用 GCC 前失败。
        all_rels = set(final_files)
        for rel in sorted(all_rels):
            parts = rel.split("/")
            for i in range(1, len(parts)):
                ancestor = "/".join(parts[:i])
                if ancestor in all_rels:
                    raise PathConflictError(
                        f"path conflict in derived snapshot: {ancestor!r} is a "
                        f"regular file but must be a directory to hold {rel!r}"
                    )

        sources = sorted(rel for rel in final_files if self._is_compilable(rel))
        if not sources:
            raise BuildError(
                "no compilable source files (.c/.cc/.cpp/.cxx) in derived snapshot"
            )

        return {
            "base_id": base_id,
            "changes": changes,
            "deletions": deletions,
            "deleted_present": deleted_present,
            "deleted_missing": deleted_missing,
            "final_files": final_files,
            "sources": sources,
        }

    def _materialize_derivation(
        self, build_id: str, plan: dict
    ) -> tuple[list[str], dict]:
        dst_src = self.store.build_src_dir(build_id)
        dst_src.mkdir(parents=True, exist_ok=True)
        final_files: dict[str, tuple[str, Path | str]] = plan["final_files"]

        # 5) 物化派生快照：未改文件建硬链接，增改文件写新 inode。
        linked_from_base = 0
        copied_from_base = 0
        for rel in sorted(final_files):
            kind, value = final_files[rel]
            dst = dst_src / rel
            # 父目录冲突已在 _plan_derivation 拦截；OS 异常也转成 BuildError。
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
            except (FileExistsError, NotADirectoryError) as exc:
                raise PathConflictError(
                    f"cannot create directory for {rel!r}: {exc}"
                ) from exc

            if kind == "link":
                src_abs = value
                assert isinstance(src_abs, Path)
                try:
                    if dst.exists() or dst.is_symlink():
                        dst.unlink()
                    os.link(src_abs, dst)
                    linked_from_base += 1
                except OSError:
                    # 跨文件系统等极端情况下退化为拷贝（仍得到独立快照）。
                    shutil.copy2(src_abs, dst)
                    copied_from_base += 1
            else:
                # 关键：若目标已作为基准硬链接存在，必须先摘除目录项，
                # 绝不能原地 truncate/write，否则会改写共享 inode、污染基准。
                if dst.exists() or dst.is_symlink():
                    dst.unlink()
                tmp = dst.with_name(dst.name + ".patch-tmp")
                tmp.write_text(value, encoding="utf-8")  # type: ignore[arg-type]
                os.replace(tmp, dst)

        summary = {
            "base_build_id": plan["base_id"],
            "added_or_modified": sorted(plan["changes"]),
            "deleted": plan["deletions"],
            "deleted_present": plan["deleted_present"],
            "deleted_missing": plan["deleted_missing"],
            "linked_from_base": linked_from_base,
            "copied_from_base": copied_from_base,
        }
        return list(plan["sources"]), summary

    @staticmethod
    def _is_compilable(rel: str) -> bool:
        return rel.endswith((".c", ".cc", ".cpp", ".cxx"))

    # ------------------------------------------------------------------ #
    # 单编译单元：缓存键 + 互斥编译/复用
    # ------------------------------------------------------------------ #
    def _process_unit(
        self,
        build_id: str,
        src_rel: str,
        resolver: IncludeResolver,
        spec: BuildRequestSpec,
    ) -> UnitResult:
        src_dir = self.store.build_src_dir(build_id)
        src_abs = src_dir / src_rel
        headers = resolver.closure(src_rel)
        source_hash = sha256_file(src_abs)
        cache_key = self._cache_key(src_rel, source_hash, headers, spec)

        work_obj = self.store.build_work_dir(build_id) / (src_rel + ".o")
        work_obj.parent.mkdir(parents=True, exist_ok=True)

        # 同一缓存键全局串行：并发构建里只有第一个真正调用 GCC。
        lock = self.locks.get(cache_key)
        with lock:
            slot = self.store.object_slot(cache_key)
            cached_obj = slot / "object.o"
            if cached_obj.is_file():
                self._materialize(cached_obj, work_obj)
                return UnitResult(
                    source=src_rel,
                    status="reused",
                    cache_key=cache_key,
                    object_path=str(work_obj),
                    included_headers=[h.rel_path for h in headers],
                )

            cmd = self._compile_command(src_abs, work_obj, src_dir, spec)
            proc = subprocess.run(cmd, capture_output=True, text=True)
            if proc.returncode != 0:
                # 失败绝不写缓存槽：其他构建与后续重试仍可使用旧缓存。
                return UnitResult(
                    source=src_rel,
                    status="failed",
                    cache_key=cache_key,
                    error=(proc.stderr or proc.stdout or "gcc failed").strip(),
                    included_headers=[h.rel_path for h in headers],
                )

            meta = {
                "cache_format_version": CACHE_FORMAT_VERSION,
                "source": src_rel,
                "source_sha256": source_hash,
                "compiler": self._compiler_signature,
                "include_dirs": list(spec.include_dirs or []),
                "cflags": list(spec.cflags or []),
                "headers": [
                    {"path": h.rel_path, "sha256": h.sha256} for h in headers
                ],
                "command": cmd,
            }
            self._publish_object(slot, work_obj, meta)
            return UnitResult(
                source=src_rel,
                status="compiled",
                cache_key=cache_key,
                object_path=str(work_obj),
                included_headers=[h.rel_path for h in headers],
            )

    def _cache_key(
        self,
        src_rel: str,
        source_hash: str,
        headers: list[IncludedFile],
        spec: BuildRequestSpec,
    ) -> str:
        payload = {
            "v": CACHE_FORMAT_VERSION,
            "compiler": self._compiler_signature,
            "source_path": src_rel,
            "source_sha256": source_hash,
            # 头文件按“解析后的工程路径 + 内容哈希”入键：
            # include 目录顺序变化、同名头抢先命中、删除抢先头后重新解析，
            # 都会改变该列表。派生快照与全量快照内容逐字一致时键完全相同。
            "include_dirs": list(spec.include_dirs or []),
            "cflags": list(spec.cflags or []),
            "headers": [[h.rel_path, h.sha256] for h in headers],
        }
        blob = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return hashlib.sha256(blob).hexdigest()

    def _compile_command(
        self,
        src_abs: Path,
        out_obj: Path,
        src_dir: Path,
        spec: BuildRequestSpec,
    ) -> list[str]:
        cmd = [self.compiler, "-c", str(src_abs), "-o", str(out_obj)]
        for inc in spec.include_dirs or []:
            cmd += ["-I", str(src_dir / inc)]
        cmd += list(spec.cflags or [])
        return cmd

    # ------------------------------------------------------------------ #
    # 缓存发布/取用（原子替换，失败不触碰旧槽）
    # ------------------------------------------------------------------ #
    def _publish_object(
        self, slot: Path, work_obj: Path, meta: dict
    ) -> None:
        slot.mkdir(parents=True, exist_ok=True)
        tmp_obj = slot / "object.o.tmp"
        shutil.copy2(work_obj, tmp_obj)
        os.replace(tmp_obj, slot / "object.o")
        self.store.write_json_atomic(slot / "meta.json", meta)

    @staticmethod
    def _materialize(cached_obj: Path, work_obj: Path) -> None:
        work_obj.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(cached_obj, work_obj)  # 硬链接，零拷贝
        except OSError:
            shutil.copy2(cached_obj, work_obj)

    # ------------------------------------------------------------------ #
    # 链接
    # ------------------------------------------------------------------ #
    def _link(
        self, build_id: str, units: list[UnitResult], spec: BuildRequestSpec
    ) -> None:
        objects = [Path(u.object_path) for u in units]  # type: ignore[arg-type]
        program = self.store.build_program_path(build_id)
        cmd = [self.compiler, *[str(o) for o in objects], "-o", str(program)]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise BuildError(
                f"link failed: {(proc.stderr or proc.stdout).strip()}"
            )

    # ------------------------------------------------------------------ #
    # 记录与文件级状态
    # ------------------------------------------------------------------ #
    def _file_statuses(
        self, src_dir: Path, sources: list[str], units: list[UnitResult]
    ) -> list[dict]:
        by_source = {u.source: u for u in units}
        # 头文件 -> 引用它的编译单元状态；任一引用方重编则标记 affected。
        header_affected: dict[str, bool] = {}
        for u in units:
            for h in u.included_headers:
                header_affected[h] = header_affected.get(h, False) or (
                    u.status == "compiled"
                )

        statuses: list[dict] = []
        for path in sorted(p.relative_to(src_dir).as_posix()
                           for p in src_dir.rglob("*") if p.is_file()):
            if self._is_compilable(path):
                u = by_source.get(path)
                status = u.status if u else "unknown"
                kind = "source"
            else:
                status = "recompiled" if header_affected.get(path) else "reused"
                kind = "header"
            statuses.append(
                {
                    "path": path,
                    "kind": kind,
                    "status": status,
                }
            )
        return statuses

    @staticmethod
    def _unit_to_dict(u: UnitResult) -> dict:
        return {
            "source": u.source,
            "status": u.status,
            "cache_key": u.cache_key,
            "included_headers": u.included_headers,
            "error": u.error,
        }

    def _persist(self, record: dict) -> None:
        self.store.write_json_atomic(
            self.store.build_record_path(record["build_id"]), record
        )
