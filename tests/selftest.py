#!/usr/bin/env python3
"""端到端自测：增量编译、换头抢先、失败缓存存活、并发与快照隔离。

用法：
  python3 tests/selftest.py --spawn                 # 临时 DATA_DIR 自起 uvicorn
  python3 tests/selftest.py --base-url http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name} {detail}")


def wait_health(base: str, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            r = httpx.get(f"{base}/health", timeout=2)
            if r.status_code == 200:
                print(f"server healthy: {r.json()}")
                return
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(0.3)
    raise RuntimeError(f"server did not become healthy: {last}")


def spawn_server() -> tuple[str, str, subprocess.Popen]:
    data_dir = tempfile.mkdtemp(prefix="cibuild-data-")
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env["DATA_DIR"] = data_dir
    env["BUILD_WORKERS"] = "4"
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=REPO_ROOT, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        wait_health(base)
    except Exception:
        proc.terminate()
        print(proc.stdout.read() if proc.stdout else "")
        raise
    return base, data_dir, proc


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def submit(base: str, payload: dict, path: str = "/api/builds") -> dict:
    r = httpx.post(f"{base}{path}", json=payload, timeout=30)
    r.raise_for_status()
    return r.json()


def wait_build(base: str, build_id: str, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        rec = httpx.get(f"{base}/api/builds/{build_id}", timeout=10).json()
        if rec["status"] != "running":
            return rec
        time.sleep(0.2)
    raise TimeoutError(build_id)


def unit(rec: dict, source: str) -> dict:
    return next(u for u in rec["units"] if u["source"] == source)


def file_status(rec: dict, path: str) -> str:
    return next(f["status"] for f in rec["files"] if f["path"] == path)


def download(base: str, rec: dict, dest: Path) -> Path:
    r = httpx.get(f"{base}/api/builds/{rec['build_id']}/download", timeout=30)
    r.raise_for_status()
    dest.write_bytes(r.content)
    dest.chmod(0o755)
    return dest


def run_prog(path: Path) -> str:
    return subprocess.run([str(path)], capture_output=True, text=True, timeout=10).stdout


# --------------------------------------------------------------------- #
# 样例工程
# --------------------------------------------------------------------- #
def sample_project() -> dict:
    return {
        "files": [
            {"path": "include/util.h",
             "content": "#ifndef UTIL_H\n#define UTIL_H\nint add(int a, int b);\n#endif\n"},
            {"path": "src/util.c",
             "content": '#include "util.h"\nint add(int a, int b) { return a + b; }\n'},
            {"path": "src/main.c",
             "content": '#include <stdio.h>\n#include "util.h"\n'
                        "int main(void){printf(\"result=%d\\n\", add(2, 40));return 0;}\n"},
        ],
        "include_dirs": ["include"],
        "cflags": ["-Wall", "-Wextra", "-O2"],
        "program_name": "demo",
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url")
    ap.add_argument("--spawn", action="store_true")
    args = ap.parse_args()

    proc = None
    data_dir = None
    if args.spawn:
        base, data_dir, proc = spawn_server()
    else:
        if not args.base_url:
            print("give --spawn or --base-url", file=sys.stderr)
            return 2
        base = args.base_url.rstrip("/")
        wait_health(base)

    work = Path(tempfile.mkdtemp(prefix="cibuild-test-"))
    try:
        scenario_sample_build(base, work)
        scenario_partial_rebuild(base, work)
        scenario_indirect_header(base, work)
        scenario_header_shadow(base, work)
        scenario_failure_keeps_cache(base, work)
        scenario_concurrency_dedup(base, work)
        scenario_snapshot_isolation(base, work)
        # ---- 增量提交（base_build_id 派生快照） ----
        scenario_incremental_parity(base, work, data_dir)
        scenario_concurrent_derivation(base, work, data_dir)
        scenario_delete_shadow_header(base, work, data_dir)
        scenario_base_missing_and_conflict(base, work, data_dir)
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        shutil.rmtree(work, ignore_errors=True)
        if data_dir:
            shutil.rmtree(data_dir, ignore_errors=True)

    print(f"\n==== {PASS} passed, {FAIL} failed ====")
    return 1 if FAIL else 0


# --------------------------------------------------------------------- #
# 场景 1：样例首编 + 下载运行 + 全量复用
# --------------------------------------------------------------------- #
def scenario_sample_build(base: str, work: Path) -> None:
    print("\n[1] 样例首编 / 下载 / 全量复用")
    proj = sample_project()
    rec1 = wait_build(base, submit(base, proj)["build_id"])
    check("首编成功", rec1["status"] == "succeeded", rec1.get("error"))
    check("两个源文件均 compiled",
          all(u["status"] == "compiled" for u in rec1["units"]))
    check("文件级状态可见",
          file_status(rec1, "src/main.c") == "compiled"
          and file_status(rec1, "include/util.h") == "recompiled")

    prog = download(base, rec1, work / "demo1")
    check("下载产物可执行且输出 result=42", run_prog(prog).strip() == "result=42",
          run_prog(prog))

    rec2 = wait_build(base, submit(base, proj)["build_id"])
    check("原样重提全部 reused",
          all(u["status"] == "reused" for u in rec2["units"]))
    check("缓存键稳定",
          unit(rec1, "src/main.c")["cache_key"]
          == unit(rec2, "src/main.c")["cache_key"])
    check("复用构建同样可下载",
          run_prog(download(base, rec2, work / "demo2")).strip() == "result=42")


# --------------------------------------------------------------------- #
# 场景 2：只改一个源文件，未受影响对象复用
# --------------------------------------------------------------------- #
def scenario_partial_rebuild(base: str, work: Path) -> None:
    print("\n[2] 单源变更的部分重编")
    proj = sample_project()
    proj["files"][2]["content"] = (
        '#include <stdio.h>\n#include "util.h"\n'
        "int main(void){printf(\"v2=%d\\n\", add(1, 1));return 0;}\n"
    )
    rec = wait_build(base, submit(base, proj)["build_id"])
    check("构建成功", rec["status"] == "succeeded", rec.get("error"))
    check("main.c 重编", unit(rec, "src/main.c")["status"] == "compiled")
    check("util.c 复用", unit(rec, "src/util.c")["status"] == "reused")
    check("产物反映新源码",
          run_prog(download(base, rec, work / "demo3")).strip() == "v2=2")


# --------------------------------------------------------------------- #
# 场景 3：间接头文件变更也要重编
# --------------------------------------------------------------------- #
def scenario_indirect_header(base: str, work: Path) -> None:
    print("\n[3] 间接引用头文件变更触发重编")
    payload = {
        "files": [
            {"path": "inc/a.h",
             "content": '#include "b.h"\n#define AVAL (BVAL + 1)\n'},
            {"path": "inc/b.h",
             "content": "#define BVAL 1\n"},
            {"path": "src/app.c",
             "content": '#include <stdio.h>\n#include "a.h"\n'
                        "int main(void){printf(\"%d\\n\", AVAL);return 0;}\n"},
        ],
        "include_dirs": ["inc"],
        "program_name": "indirect",
    }
    rec1 = wait_build(base, submit(base, payload)["build_id"])
    check("首编成功", rec1["status"] == "succeeded", rec1.get("error"))
    check("闭包同时包含 a.h 与 b.h",
          set(unit(rec1, "src/app.c")["included_headers"]) == {"inc/a.h", "inc/b.h"})
    check("输出 2", run_prog(download(base, rec1, work / "ind1")).strip() == "2")

    payload["files"][1]["content"] = "#define BVAL 40\n"  # 只改 b.h
    rec2 = wait_build(base, submit(base, payload)["build_id"])
    check("b.h 变更后 app.c 重编",
          unit(rec2, "src/app.c")["status"] == "compiled")
    check("缓存键随间接头变化",
          unit(rec1, "src/app.c")["cache_key"]
          != unit(rec2, "src/app.c")["cache_key"])
    check("输出 41", run_prog(download(base, rec2, work / "ind2")).strip() == "41")


# --------------------------------------------------------------------- #
# 场景 4：新增同名头抢先被选中，旧头未改也要重编
# --------------------------------------------------------------------- #
def scenario_header_shadow(base: str, work: Path) -> None:
    print("\n[4] 同名头抢先（include 目录顺序）")
    base_payload = {
        "files": [
            {"path": "inc_a/greet.h", 'content': '#define GREETING "A"\n'},
            {"path": "inc_b/greet.h", 'content': '#define GREETING "B"\n'},
            {"path": "src/main.c",
             "content": '#include <stdio.h>\n#include "greet.h"\n'
                        "int main(void){printf(\"%s\\n\", GREETING);return 0;}\n"},
        ],
        "include_dirs": ["inc_a", "inc_b"],
        "program_name": "shadow",
    }
    rec1 = wait_build(base, submit(base, base_payload)["build_id"])
    check("按目录顺序选中 inc_a/greet.h",
          unit(rec1, "src/main.c")["included_headers"] == ["inc_a/greet.h"])
    check("输出 A", run_prog(download(base, rec1, work / "sh1")).strip() == "A")
    old_key = unit(rec1, "src/main.c")["cache_key"]

    # 新增一个更靠前目录里的同名头；旧头与源码均不动。
    shadowed = json_clone(base_payload)
    shadowed["include_dirs"] = ["inc_first", "inc_a", "inc_b"]
    shadowed["files"].insert(
        0, {"path": "inc_first/greet.h", 'content': '#define GREETING "FIRST"\n'}
    )
    rec2 = wait_build(base, submit(base, shadowed)["build_id"])
    check("新头抢先被选中",
          unit(rec2, "src/main.c")["included_headers"] == ["inc_first/greet.h"])
    check("旧头未改但触发重编",
          unit(rec2, "src/main.c")["status"] == "compiled")
    check("缓存键改变", unit(rec2, "src/main.c")["cache_key"] != old_key)
    check("输出 FIRST", run_prog(download(base, rec2, work / "sh2")).strip() == "FIRST")

    # 撤掉抢先头、恢复目录顺序：应重新命中最初的缓存对象。
    rec3 = wait_build(base, submit(base, base_payload)["build_id"])
    check("恢复后复用最初缓存",
          unit(rec3, "src/main.c")["status"] == "reused"
          and unit(rec3, "src/main.c")["cache_key"] == old_key)
    check("输出仍为 A", run_prog(download(base, rec3, work / "sh3")).strip() == "A")


def json_clone(obj):
    import json
    return json.loads(json.dumps(obj))


# --------------------------------------------------------------------- #
# 场景 5：编译失败不破坏旧缓存，原缓存仍可复用
# --------------------------------------------------------------------- #
def scenario_failure_keeps_cache(base: str, work: Path) -> None:
    print("\n[5] 失败构建后原有缓存仍可用")
    proj = sample_project()
    good = wait_build(base, submit(base, proj)["build_id"])
    good_keys = {u["source"]: u["cache_key"] for u in good["units"]}

    cache_before = {e["cache_key"] for e in httpx.get(f"{base}/api/cache").json()}

    broken = json_clone(proj)
    broken["files"][2]["content"] = "int main(void){ this is not c }\n"
    bad = wait_build(base, submit(base, broken)["build_id"])
    check("失败状态返回", bad["status"] == "failed")
    check("失败单元带 gcc 错误信息",
          unit(bad, "src/main.c")["status"] == "failed"
          and bool(unit(bad, "src/main.c")["error"]))
    check("失败构建无下载链接", bad["download_path"] is None)

    cache_after = {e["cache_key"] for e in httpx.get(f"{base}/api/cache").json()}
    check("缓存槽未被失败写入", cache_after == cache_before)

    again = wait_build(base, submit(base, proj)["build_id"])
    check("回退好源码后全部复用旧缓存",
          all(u["status"] == "reused" for u in again["units"])
          and {u["source"]: u["cache_key"] for u in again["units"]} == good_keys)


# --------------------------------------------------------------------- #
# 场景 6：并发相同构建只编译一次，且全部成功
# --------------------------------------------------------------------- #
def scenario_concurrency_dedup(base: str, work: Path) -> None:
    print("\n[6] 并发构建去重（同一缓存键全局只编译一次）")
    # 用独有路径保证冷缓存，不被前序场景预热的缓存干扰。
    proj = {
        "files": [
            {"path": "cc_dedup/util.h",
             "content": "#ifndef CCU_H\n#define CCU_H\nint dbl(int x);\n#endif\n"},
            {"path": "cc_dedup/util.c",
             "content": '#include "util.h"\nint dbl(int x){return x * 2;}\n'},
            {"path": "cc_dedup/main.c",
             "content": '#include <stdio.h>\n#include "util.h"\n'
                        "int main(void){printf(\"d=%d\\n\", dbl(21));return 0;}\n"},
        ],
        "include_dirs": ["cc_dedup"],
        "program_name": "cc",
    }
    n = 8
    ids = [submit(base, proj)["build_id"] for _ in range(n)]
    recs = [wait_build(base, bid) for bid in ids]
    check("8 个并发构建全部成功", all(r["status"] == "succeeded" for r in recs))

    compiled = sum(1 for r in recs for u in r["units"] if u["status"] == "compiled")
    reused = sum(1 for r in recs for u in r["units"] if u["status"] == "reused")
    check("仅 2 个对象真正编译，其余 14 个复用", compiled == 2 and reused == 2 * (n - 1),
          f"compiled={compiled} reused={reused}")

    keys = {(u["source"], u["cache_key"]) for r in recs for u in r["units"]}
    check("同源缓存键全局一致", len(keys) == 2)

    cache = httpx.get(f"{base}/api/cache").json()
    check("缓存中每个编译单元仅一份",
          len([e for e in cache if e["source"].startswith("cc_dedup/")]) == 2)

    for i, r in enumerate(recs):
        out = run_prog(download(base, r, work / f"cc{i}"))
        if out.strip() != "d=42":
            check(f"并发产物 {i} 可运行", False, out)
            break
    else:
        check("8 个并发产物均可运行且输出正确", True)


# --------------------------------------------------------------------- #
# 场景 7：并发不同提交各用各的快照，产物互不串
# --------------------------------------------------------------------- #
def scenario_snapshot_isolation(base: str, work: Path) -> None:
    print("\n[7] 并发不同提交的快照隔离")
    def proj(value: int) -> dict:
        return {
            "files": [
                {"path": "src/iso.c",
                 "content": '#include <stdio.h>\n'
                            f"int main(void){{printf(\"iso={value}\\n\");return 0;}}\n"},
            ],
            "program_name": f"iso{value}",
        }

    values = [11, 22, 33, 44, 55]
    ids = [submit(base, proj(v))["build_id"] for v in values]
    recs = [wait_build(base, bid) for bid in ids]
    check("5 个差异化并发构建全部成功",
          all(r["status"] == "succeeded" for r in recs))
    ok = True
    for v, r in zip(values, recs):
        out = run_prog(download(base, r, work / f"iso{v}")).strip()
        if out != f"iso={v}":
            ok = False
            print(f"    期望 iso={v}，实际 {out}")
    check("各产物与提交源码一一对应", ok)


# --------------------------------------------------------------------- #
# 共享小工具：文件系统 inode 核对（仅 --spawn 且同机 DATA_DIR 时可用）
# --------------------------------------------------------------------- #
def src_on_disk(data_dir: str | None, build_id: str, rel: str) -> Path | None:
    if data_dir is None:
        return None
    return Path(data_dir) / "builds" / build_id / "src" / rel


def post_raw(base: str, path: str, payload: dict | None = None):
    return httpx.post(f"{base}{path}", json=payload, timeout=30)


# --------------------------------------------------------------------- #
# 场景 8：增量提交的缓存键对等 + 硬链接共享 + 基准不可变
# --------------------------------------------------------------------- #
def scenario_incremental_parity(base: str, work: Path, data_dir: str | None) -> None:
    print("\n[8] 增量 vs 全量缓存键一致 / 硬链接共享 / 基准不变")
    proj = {
        "files": [
            {"path": "ip/util.h",
             "content": "#ifndef IP_U\n#define IP_U\nint triple(int x);\n#endif\n"},
            {"path": "ip/util.c",
             "content": '#include "util.h"\nint triple(int x){return x*3;}\n'},
            {"path": "ip/main.c",
             "content": '#include <stdio.h>\n#include "util.h"\n'
                        "int main(void){printf(\"ip=%d\\n\",triple(14));return 0;}\n"},
        ],
        "include_dirs": ["ip"],
        "cflags": ["-O2"],
        "program_name": "ip",
    }
    b = wait_build(base, submit(base, proj)["build_id"])
    check("基准全量构建成功", b["status"] == "succeeded", b.get("error"))
    keys0 = {u["source"]: u["cache_key"] for u in b["units"]}
    base_id = b["build_id"]
    check("基准产物输出 ip=42",
          run_prog(download(base, b, work / "ip_base")).strip() == "ip=42")

    # 8.1 无改动增量：参数全部继承，键必须与全量完全一致并全部复用。
    noop = wait_build(base, submit(base, {
        "base_build_id": base_id, "changes": [],
    }, path="/api/builds/incremental")["build_id"])
    check("空增量成功", noop["status"] == "succeeded", noop.get("error"))
    check("空增量全部 reused",
          all(u["status"] == "reused" for u in noop["units"]))
    check("继承基准 include_dirs/cflags/program_name",
          noop["include_dirs"] == ["ip"] and noop["cflags"] == ["-O2"]
          and noop["program_name"] == "ip")
    check("空增量缓存键与全量逐一相等",
          {u["source"]: u["cache_key"] for u in noop["units"]} == keys0)
    check("记录标明派生关系",
          noop.get("base_build_id") == base_id and noop.get("incremental") is True)

    # 8.2 未改文件以硬链接共享基准 inode。
    if data_dir:
        shared = []
        for rel in ["ip/util.h", "ip/util.c", "ip/main.c"]:
            p0 = src_on_disk(data_dir, base_id, rel)
            p1 = src_on_disk(data_dir, noop["build_id"], rel)
            shared.append(p0.stat().st_ino == p1.stat().st_ino
                          and p0.stat().st_dev == p1.stat().st_dev
                          and p0.stat().st_nlink >= 2)
        check("三个未改文件均与基准硬链接共享 inode", all(shared), str(shared))
        check("changes 记录 linked_from_base=3",
              (noop.get("changes") or {}).get("linked_from_base") == 3,
              str(noop.get("changes")))
    else:
        print("  SKIP inode 核对（--base-url 外部服务无 DATA_DIR）")

    # 8.3 用别名字段/端点再做一次 no-op，验证契约宽容度。
    r_alias = post_raw(base, "/api/builds", {
        "base": base_id, "changes": {}, "deletions": [],
    })
    check("别名字段(base/changes dict/deletions)被接受为 202",
          r_alias.status_code == 202, str(r_alias.status_code))
    alias_rec = wait_build(base, r_alias.json()["build_id"])
    check("别名请求同样全部 reused",
          alias_rec["status"] == "succeeded"
          and all(u["status"] == "reused" for u in alias_rec["units"]),
          alias_rec.get("error"))

    # 8.4 只改 main.c 的增量。
    new_main = ('#include <stdio.h>\n#include "util.h"\n'
                "int main(void){printf(\"ip2=%d\\n\",triple(1));return 0;}\n")
    inc = wait_build(base, submit(base, {
        "base_build_id": base_id,
        "files": [{"path": "ip/main.c", "content": new_main}],
        "include_dirs": ["ip"], "cflags": ["-O2"], "program_name": "ip",
    })["build_id"])
    check("增量改 main.c 成功", inc["status"] == "succeeded", inc.get("error"))
    check("main.c compiled / util.c reused",
          unit(inc, "ip/main.c")["status"] == "compiled"
          and unit(inc, "ip/util.c")["status"] == "reused")
    check("增量产物反映新源码 ip2=3",
          run_prog(download(base, inc, work / "ip_inc")).strip() == "ip2=3")

    if data_dir:
        p0 = src_on_disk(data_dir, base_id, "ip/main.c")
        p1 = src_on_disk(data_dir, inc["build_id"], "ip/main.c")
        pu0 = src_on_disk(data_dir, base_id, "ip/util.c")
        pu1 = src_on_disk(data_dir, inc["build_id"], "ip/util.c")
        check("增改文件是独立新 inode（不回写基准）",
              p0.stat().st_ino != p1.stat().st_ino)
        check("未改 util.c 仍共享 inode",
              pu0.stat().st_ino == pu1.stat().st_ino)

    # 8.5 合成后的整棵树用全量提交：缓存键必须与增量一致，且反过来复用增量对象。
    full2 = json_clone(proj)
    full2["files"][2]["content"] = new_main
    f2 = wait_build(base, submit(base, full2)["build_id"])
    ki = {u["source"]: u["cache_key"] for u in inc["units"]}
    kf = {u["source"]: u["cache_key"] for u in f2["units"]}
    check("增改后增量与全量缓存键完全一致", ki == kf)
    check("等价全量构建直接复用增量焐热的缓存",
          all(u["status"] == "reused" for u in f2["units"]),
          str([(u["source"], u["status"]) for u in f2["units"]]))
    check("等价全量产物输出 ip2=3",
          run_prog(download(base, f2, work / "ip_full2")).strip() == "ip2=3")

    # 8.6 基准内容与产物始终不变。
    check("基准产物仍输出 ip=42（基准未被污染）",
          run_prog(download(base, b, work / "ip_base_retry")).strip() == "ip=42")
    if data_dir:
        txt = src_on_disk(data_dir, base_id, "ip/main.c").read_text(encoding="utf-8")
        check("基准 main.c 磁盘内容保持原样", "ip=%d" in txt and "ip2" not in txt)


# --------------------------------------------------------------------- #
# 场景 9：同一基准并发派生，彼此不可见，基准不变
# --------------------------------------------------------------------- #
def scenario_concurrent_derivation(base: str, work: Path, data_dir: str | None) -> None:
    print("\n[9] 并发增量派生隔离（同一基准 / 各自改动 / 基准不变）")
    proj = {
        "files": [
            {"path": "cd/h.h", "content": "#define V 0\n"},
            {"path": "cd/main.c",
             "content": '#include <stdio.h>\n#include "h.h"\n'
                        "int main(void){printf(\"cd=%d\\n\",V);return 0;}\n"},
        ],
        "include_dirs": ["cd"],
        "program_name": "cd",
    }
    b = wait_build(base, submit(base, proj)["build_id"])
    check("并发派生基准构建成功", b["status"] == "succeeded", b.get("error"))
    base_id = b["build_id"]
    check("基准输出 cd=0",
          run_prog(download(base, b, work / "cd_base")).strip() == "cd=0")

    n = 6

    def derive(i: int) -> dict:
        payload = {
            "base_build_id": base_id,
            "changes": [
                {"path": "cd/h.h", "content": f"#define V {100 + i}\n"},
                # 每个派生加一个独有标记头，验证彼此文件不可见。
                {"path": f"cd/marker_{i}.h", "content": f"#define MARK {i}\n"},
            ],
        }
        rid = submit(base, payload, path="/api/builds/incremental")["build_id"]
        rec = wait_build(base, rid)
        out = run_prog(download(base, rec, work / f"cd_{i}")).strip()
        inode_main = inode_h = None
        markers_visible = None
        if data_dir:
            droot = Path(data_dir) / "builds" / rid / "src" / "cd"
            bmain = src_on_disk(data_dir, base_id, "cd/main.c").stat().st_ino
            dmain = (droot / "main.c").stat().st_ino
            bh = src_on_disk(data_dir, base_id, "cd/h.h").stat().st_ino
            dh = (droot / "h.h").stat().st_ino
            inode_main = (bmain == dmain)
            inode_h = (bh != dh)
            markers_visible = sorted(
                p.name for p in droot.glob("marker_*.h")
            ) == [f"marker_{i}.h"]
        return {
            "i": i, "rec": rec, "out": out,
            "share_main": inode_main, "fresh_h": inode_h,
            "markers_visible": markers_visible, "build_id": rid,
        }

    with ThreadPoolExecutor(max_workers=n) as pool:
        rows = list(pool.map(derive, range(n)))

    check("6 个并发派生全部 succeeded",
          all(r["rec"]["status"] == "succeeded" for r in rows),
          str([(r["i"], r["rec"].get("error")) for r in rows if r["rec"]["status"] != "succeeded"]))
    expected = {f"cd={100 + i}" for i in range(n)}
    check("每个产物只反映自己的改动", {r["out"] for r in rows} == expected,
          str([r["out"] for r in rows]))
    if data_dir:
        check("各派生未改 main.c 均共享基准 inode",
              all(r["share_main"] for r in rows))
        check("各派生修改的 h.h 均为新 inode",
              all(r["fresh_h"] for r in rows))
        check("每个派生快照只看得到自己的 marker（彼此不可见）",
              all(r["markers_visible"] for r in rows),
              str([r["markers_visible"] for r in rows]))
        base_h = src_on_disk(data_dir, base_id, "cd/h.h").read_text(encoding="utf-8")
        check("并发派生后基准 h.h 仍是 V 0", base_h == "#define V 0\n", repr(base_h))
    else:
        print("  SKIP inode/隔离文件核对（--base-url 外部服务）")
    check("并发后基准产物仍输出 cd=0",
          run_prog(download(base, b, work / "cd_base_after")).strip() == "cd=0")


# --------------------------------------------------------------------- #
# 场景 10：删掉优先命中的同名头后重新解析依赖并命中原缓存
# --------------------------------------------------------------------- #
def scenario_delete_shadow_header(base: str, work: Path, data_dir: str | None) -> None:
    print("\n[10] 增量删除抢先同名头 -> 重新解析依赖 / 缓存键回归")

    def payload(dirs, with_first: bool) -> dict:
        files = [
            {"path": "inc_a/greet.h", 'content': '#define GREETING "A"\n'},
            {"path": "inc_b/greet.h", 'content': '#define GREETING "B"\n'},
            {"path": "src/main.c",
             "content": '#include <stdio.h>\n#include "greet.h"\n'
                        "int main(void){printf(\"%s\\n\",GREETING);return 0;}\n"},
        ]
        if with_first:
            files.insert(0, {"path": "inc_first/greet.h",
                             'content': '#define GREETING "FIRST"\n'})
        return {"files": files, "include_dirs": dirs, "program_name": "shadow_inc"}

    # 先有“原始解析到 inc_a”的成功构建，焐热其缓存键。
    orig = wait_build(base, submit(base, payload(["inc_a", "inc_b"], False))["build_id"])
    check("原始构建选中 inc_a/greet.h",
          unit(orig, "src/main.c")["included_headers"] == ["inc_a/greet.h"])
    orig_key = unit(orig, "src/main.c")["cache_key"]
    check("原始输出 A",
          run_prog(download(base, orig, work / "si_orig")).strip() == "A")

    # 再提交带抢先头的全量构建。
    shadow = wait_build(base, submit(
        base, payload(["inc_first", "inc_a", "inc_b"], True))["build_id"])
    check("抢先构建选中 inc_first/greet.h",
          unit(shadow, "src/main.c")["included_headers"] == ["inc_first/greet.h"])
    check("抢先输出 FIRST",
          run_prog(download(base, shadow, work / "si_shadow")).strip() == "FIRST")

    # 增量删除抢先头（连目录前缀一起删），并把 -I 恢复为原始两个目录。
    dele = wait_build(base, submit(base, {
        "base_build_id": shadow["build_id"],
        "changes": [],
        "deleted_paths": ["inc_first"],
        "include_dirs": ["inc_a", "inc_b"],
    }, path="/api/builds/incremental")["build_id"])
    u = unit(dele, "src/main.c")
    check("删除抢先头后构建成功", dele["status"] == "succeeded", dele.get("error"))
    check("依赖重新解析到 inc_a/greet.h", u["included_headers"] == ["inc_a/greet.h"],
          str(u["included_headers"]))
    check("缓存键与原始构建完全一致", u["cache_key"] == orig_key)
    check("直接复用原始缓存对象（无需重编）", u["status"] == "reused", u["status"])
    check("删除后输出回到 A",
          run_prog(download(base, dele, work / "si_del")).strip() == "A")
    check("changes 记录了删除路径",
          (dele.get("changes") or {}).get("deleted") == ["inc_first"],
          str(dele.get("changes")))

    # 只删文件、保留三个 -I 目录：同样必须重新解析（键不同于抢先态）。
    dele_file = wait_build(base, submit(base, {
        "base_build_id": shadow["build_id"],
        "deleted_paths": ["inc_first/greet.h"],
    }, path="/api/builds/incremental")["build_id"])
    uf = unit(dele_file, "src/main.c")
    check("仅删文件也重新解析到 inc_a/greet.h",
          uf["included_headers"] == ["inc_a/greet.h"])
    check("新解析下输出 A",
          run_prog(download(base, dele_file, work / "si_delfile")).strip() == "A")
    check("缓存键已离开抢先态",
          uf["cache_key"] != unit(shadow, "src/main.c")["cache_key"])

    # 与“删除后合成树 + 相同参数”的全量提交键一致（缓存键对等）。
    after_full = wait_build(base, submit(
        base, payload(["inc_first", "inc_a", "inc_b"], False))["build_id"])
    check("仅删文件的增量键 == 同树同参全量键",
          uf["cache_key"] == unit(after_full, "src/main.c")["cache_key"])


# --------------------------------------------------------------------- #
# 场景 11：基准缺失 / 文件目录冲突 -> 编译前失败；非法请求 422
# --------------------------------------------------------------------- #
def scenario_base_missing_and_conflict(
    base: str, work: Path, data_dir: str | None
) -> None:
    print("\n[11] 基准缺失 / 合成冲突在编译前失败 + 非法路径 422")
    proj = sample_project()
    good = wait_build(base, submit(base, proj)["build_id"])
    good_id = good["build_id"]

    # 11.1 未知基准号：202 + failed 记录，error_code=base_not_found，且无单元编译。
    r = post_raw(base, "/api/builds/incremental",
                 {"base_build_id": "0" * 32, "changes": []})
    check("未知基准仍返回 202 构建记录", r.status_code == 202, str(r.status_code))
    immediate = r.json()
    check("响应即刻为 failed（同步预检，编译前）",
          immediate.get("status") == "failed"
          and immediate.get("error_code") == "base_not_found",
          str(immediate.get("error_code")))
    rec = wait_build(base, immediate["build_id"])
    check("未知基准记录失败且无编译单元",
          rec["status"] == "failed" and rec["units"] == [], rec.get("error"))

    # 11.2 基准构建未成功（用一个 running/failed 号）——构造一个编译失败基准。
    broken = json_clone(proj)
    broken["files"][2]["content"] = "int main(void){ not c }\n"
    bad_base = wait_build(base, submit(base, broken)["build_id"])
    check("失败基准本身为 failed", bad_base["status"] == "failed")
    r2 = post_raw(base, "/api/builds/incremental",
                  {"base_build_id": bad_base["build_id"], "changes": []})
    rec2 = wait_build(base, r2.json()["build_id"])
    check("不允许从 failed 构建派生（base_not_succeeded）",
          rec2["status"] == "failed"
          and rec2.get("error_code") == "base_not_succeeded",
          str(rec2.get("error_code")))

    if data_dir:
        # 11.3 基准 src 整个缺失。
        gone = wait_build(base, submit(base, proj)["build_id"])
        shutil.rmtree(Path(data_dir) / "builds" / gone["build_id"] / "src")
        r3 = post_raw(base, "/api/builds/incremental",
                      {"base_build_id": gone["build_id"], "changes": []})
        check("src 丢失时提交响应即刻 failed/base_source_missing",
              r3.json().get("status") == "failed"
              and r3.json().get("error_code") == "base_source_missing",
              str(r3.json().get("error_code")))
        rec3 = wait_build(base, r3.json()["build_id"])
        check("src 丢失构建失败且无单元（编译前）",
              rec3["status"] == "failed" and rec3["units"] == [])

        # 11.4 基准只缺一个记录在案的文件。
        partial = wait_build(base, submit(base, proj)["build_id"])
        victim = Path(data_dir) / "builds" / partial["build_id"] / "src" / "include" / "util.h"
        victim.unlink()
        r4 = post_raw(base, "/api/builds/incremental", {
            "base_build_id": partial["build_id"],
            "changes": [{"path": "x.c", "content": "int x;\n"}],
        })
        rec4 = wait_build(base, r4.json()["build_id"])
        check("基准缺单个文件也在编译前报 base_source_missing",
              rec4["status"] == "failed"
              and rec4.get("error_code") == "base_source_missing"
              and rec4["units"] == [],
              f"{rec4.get('error_code')} {rec4.get('error')}")
    else:
        print("  SKIP 磁盘缺文件核对（--base-url 外部服务）")

    # 11.5 合成后文件/目录冲突（两个方向），都必须 path_conflict 且无单元。
    conf = post_raw(base, "/api/builds/incremental", {
        "base_build_id": good_id,
        "changes": [{"path": "include", "content": "I am a file, not a dir\n"}],
    })
    check("文件占用目录路径 -> 即刻 path_conflict",
          conf.status_code == 202
          and conf.json().get("status") == "failed"
          and conf.json().get("error_code") == "path_conflict",
          str(conf.status_code) + " " + str(conf.json().get("error_code")))
    crec = wait_build(base, conf.json()["build_id"])
    check("冲突构建无编译单元", crec["units"] == [])

    base_with_file = {
        "files": [
            {"path": "flat", "content": "i am a regular file\n"},
            {"path": "m.c",
             "content": '#include <stdio.h>\nint main(void){puts("ok");return 0;}\n'},
        ],
    }
    bf = wait_build(base, submit(base, base_with_file)["build_id"])
    conf2 = post_raw(base, "/api/builds/incremental", {
        "base_build_id": bf["build_id"],
        "changes": [{"path": "flat/x.h", "content": "#define X 1\n"}],
    })
    rec_c2 = wait_build(base, conf2.json()["build_id"])
    check("目录路径被基准文件占用 -> path_conflict",
          rec_c2["status"] == "failed"
          and rec_c2.get("error_code") == "path_conflict",
          str(rec_c2.get("error_code")))

    # 11.6 请求级非法输入仍按既有约定 422。
    bad_path = post_raw(base, "/api/builds/incremental", {
        "base_build_id": good_id,
        "changes": [{"path": "../escape.c", "content": "int x;\n"}],
    })
    check("增量路径穿越返回 422", bad_path.status_code == 422, str(bad_path.status_code))
    bad_del = post_raw(base, "/api/builds/incremental", {
        "base_build_id": good_id, "deleted_paths": ["/etc/passwd"],
    })
    check("删除绝对路径返回 422", bad_del.status_code == 422, str(bad_del.status_code))
    empty_full = post_raw(base, "/api/builds", {"files": []})
    check("无 base 且 files 为空的全量请求返回 422",
          empty_full.status_code == 422, str(empty_full.status_code))
    malformed_base = post_raw(base, "/api/builds/incremental",
                             {"base_build_id": "../etc", "changes": []})
    check("非法构建号格式返回 422",
          malformed_base.status_code == 422, str(malformed_base.status_code))

    # 11.7 失败/冲突都不影响原基准再次派生成功。
    again = wait_build(base, submit(base, {
        "base_build_id": good_id, "changes": [],
    }, path="/api/builds/incremental")["build_id"])
    check("各类失败后同一基准仍可正常派生且全部 reused",
          again["status"] == "succeeded"
          and all(u["status"] == "reused" for u in again["units"]),
          again.get("error"))


if __name__ == "__main__":
    sys.exit(main())
