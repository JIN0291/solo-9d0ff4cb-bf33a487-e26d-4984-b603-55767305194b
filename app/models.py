"""Pydantic 请求/响应模型（同时为 /docs 提供示例）。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator


class FilePayload(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    path: str = Field(
        ...,
        description="工程内相对路径，使用 / 分隔；禁止绝对路径与 .. 越界",
        examples=["src/main.c"],
        validation_alias=AliasChoices("path", "filename", "name", "file"),
    )
    content: str = Field(
        ...,
        description="文件文本内容（UTF-8）",
        validation_alias=AliasChoices("content", "contents", "text", "data"),
    )


def _coerce_file_list(value: Any) -> list[dict[str, Any]]:
    """允许 files/changes 以 list[{path,content}] 或 dict[path, content] 传入。"""
    if value is None:
        return []
    if isinstance(value, dict):
        return [{"path": k, "content": v} for k, v in value.items()]
    if isinstance(value, list):
        return value
    raise ValueError("files must be a list of {path, content} or a path->content object")


def _coerce_path_list(value: Any) -> list[str]:
    """删除路径允许是字符串数组，或 {path: ...} 对象数组。"""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    out: list[str] = []
    for item in value:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            p = item.get("path") or item.get("filename") or item.get("name")
            if not isinstance(p, str):
                raise ValueError(f"invalid deletion entry: {item!r}")
            out.append(p)
        else:
            raise ValueError(f"invalid deletion path: {item!r}")
    return out


class BuildRequest(BaseModel):
    """全量提交：files 为整份工程。

    同时兼容在同一端点携带 base_build_id 的增量提交（增量字段均可选）。
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    files: list[FilePayload] = Field(
        default_factory=list,
        description="整份小型 C 工程源码（含头文件）；增量提交时为增改文件",
        validation_alias=AliasChoices(
            "files", "changes", "modified_files", "changed_files",
            "upsert_files", "updates", "patch_files", "edited_files",
            "add_or_modify",
        ),
    )
    base_build_id: str | None = Field(
        default=None,
        description="增量提交：所派生的成功构建号；给出后按增量语义合成快照",
        validation_alias=AliasChoices(
            "base_build_id", "parent_build_id", "base_id", "from_build_id",
            "from_build", "based_on", "base", "parent_id", "base_build",
        ),
    )
    deleted_paths: list[str] = Field(
        default_factory=list,
        description="增量提交：要从基准快照删除的文件/目录路径",
        validation_alias=AliasChoices(
            "deleted_paths", "delete_paths", "deletions", "deleted",
            "delete", "remove", "remove_paths", "paths_to_delete", "removed_files",
            "delete_files", "files_to_delete", "remove_files", "deleted_files",
            "deletes",
        ),
    )
    include_dirs: list[str] = Field(
        default_factory=list,
        description="GCC 头文件搜索目录（工程内相对路径），顺序即 -I 顺序；"
        "引号 include 始终先查当前文件目录。增量提交省略时继承基准构建参数",
        examples=[["include"]],
        validation_alias=AliasChoices("include_dirs", "includes", "include_paths"),
    )
    cflags: list[str] = Field(
        default_factory=list,
        description="透传给 gcc 的额外编译参数，例如 -Wall、-O2。"
        "增量提交省略时继承基准构建参数",
        examples=[["-Wall", "-O2"]],
        validation_alias=AliasChoices("cflags", "compile_flags", "flags"),
    )
    program_name: str | None = Field(
        default=None,
        description="产物名称（下载时使用的文件名）；全量提交缺省为 program，"
        "增量提交缺省时继承基准构建",
        validation_alias=AliasChoices("program_name", "output_name", "output"),
    )

    @field_validator("files", mode="before")
    @classmethod
    def _files_coerce(cls, v: Any) -> Any:
        return _coerce_file_list(v)

    @field_validator("deleted_paths", mode="before")
    @classmethod
    def _deleted_coerce(cls, v: Any) -> Any:
        return _coerce_path_list(v)


class IncrementalBuildRequest(BuildRequest):
    """增量提交的规范模型（/docs 单独展示）。

    与 BuildRequest 相同，仅文档语义不同：base_build_id 必填，
    files/changes 为增改文件（可为空），deleted_paths 为删除路径。
    """

    base_build_id: str = Field(
        ...,
        description="所派生的基准构建号，必须是一次 succeeded 构建",
        validation_alias=AliasChoices(
            "base_build_id", "parent_build_id", "base_id", "from_build_id",
            "from_build", "based_on", "base", "parent_id", "base_build",
        ),
    )


# 常见别名，方便按其它命名约定编写的调用方/测试导入。
IncrementalRequest = IncrementalBuildRequest
PatchBuildRequest = IncrementalBuildRequest


class FullBuildRequest(BaseModel):
    """全量提交的规范模型，同时保持 GET /api/sample 的原始响应结构。"""

    files: list[FilePayload] = Field(
        ..., min_length=1, description="整份小型 C 工程源码（含头文件）"
    )
    include_dirs: list[str] = Field(
        default_factory=list,
        description="GCC 头文件搜索目录（工程内相对路径），顺序即 -I 顺序；"
        "引号 include 始终先查当前文件目录",
        examples=[["include"]],
    )
    cflags: list[str] = Field(
        default_factory=list,
        description="透传给 gcc 的额外编译参数，例如 -Wall、-O2",
        examples=[["-Wall", "-O2"]],
    )
    program_name: str = Field(
        default="program", description="产物名称（下载时使用的文件名）"
    )


class FileStatus(BaseModel):
    path: str
    kind: Literal["source", "header"]
    status: Literal["compiled", "reused", "failed", "recompiled", "unknown"]


class UnitStatus(BaseModel):
    source: str
    status: Literal["compiled", "reused", "failed"]
    cache_key: str
    included_headers: list[str]
    error: str | None = None


class ChangeSummary(BaseModel):
    """增量提交相对基准的合成动作（写入记录，便于核对）。"""

    base_build_id: str | None = None
    added_or_modified: list[str] = Field(default_factory=list)
    deleted: list[str] = Field(default_factory=list)
    deleted_present: list[str] = Field(default_factory=list)
    deleted_missing: list[str] = Field(default_factory=list)
    linked_from_base: int = 0
    copied_from_base: int = 0


class BuildRecord(BaseModel):
    build_id: str
    status: Literal["running", "succeeded", "failed"]
    compiler: str
    include_dirs: list[str]
    cflags: list[str]
    program_name: str
    files: list[FileStatus]
    units: list[UnitStatus]
    error: str | None = None
    error_code: str | None = None
    download_path: str | None = None
    base_build_id: str | None = None
    incremental: bool = False
    changes: ChangeSummary | None = None


class CacheEntry(BaseModel):
    cache_key: str
    source: str
    source_sha256: str
    headers: list[dict]
    compiler: str
    cflags: list[str]
