# CI 增量编译 API

接收小型 C 工程的整份源码，由 GCC 按样例的目录顺序解析 `#include`，
以**编译单元 + 内容哈希**做对象级增量编译的 FastAPI 服务。

CI 只改几份文件时，不必再向 `/api/builds` 重传整份工程：可以一次**增量提交**，
给出某个成功构建号、增改文件内容和要删除的路径，即可从该构建的不可变快照
**硬链接派生**出新快照继续构建。原有全量提交完全保留。

## 能力一览

- 整份源码经 HTTP 提交，每次构建在独立目录中落一份**不可变快照**；
- **增量派生提交**：传入成功构建号 `base_build_id`、增改文件 `changes`、
  删除路径 `deleted_paths`；派生目录只真正写入增改文件，其余文件以硬链接
  共享基准快照的磁盘内容（同一 inode）；
- **并发派生隔离**：每个派生构建是独立 `builds/<id>/src` 目录，多个请求可从
  同一基准并发派生，各自改动互不可见；增改文件写新 inode，基准目录永不被
  写改，基准产物始终可下载；
- **编译前失败**：基准构建号不存在 / 未成功 / 基准源码快照缺失（整目录或记录
  在案的个别文件），或合成后出现“文件与目录同名冲突”，都在调用 GCC 之前
  落为 `failed` 记录（带 `error_code`），不产生编译单元；
- **缓存键对等**：头文件依赖与缓存键一律在**完整派生快照**上用**本次参数**
  重新解析/计算。合成后的文件树与参数若和某次全量提交完全一致，两者缓存键
  逐一相同，可直接互相复用对象；
- **删除抢先同名头后重新解析**：删除更靠前 `-I` 目录里的同名头后，解析器在
  完整派生快照上重跑闭包，引用它的单元会改解析到下一个同名头；若此时文件树
  与参数回到早先全量构建的状态，缓存键也回归并直接 `reused`；
- 按 GCC 语义解析头文件：`"x.h"` 先查当前文件目录，再按 `include_dirs`
  （即 `-I`）顺序查；`<x.h>` 只走 `-I`，工程内未命中视为系统头；
- 源文件或其**直接/间接**引用的任一工程内头文件内容变化 → 该单元重编，
  其他单元的对象文件照常复用；
- **同名头抢先**：新增更靠前目录中的同名头，即使旧头与源码都没改，解析到的
  头路径变化也会改变缓存键并触发重编；撤掉抢先头后重新命中原缓存；
- 并发构建各用各提交时的快照；同一缓存键全局互斥，N 个相同并发构建只有一个
  真正调用 GCC，其余复用；
- 编译/链接失败**不写缓存槽**，原有缓存继续可用，重试好源码仍全部复用；
- 成功后可下载可执行文件，并能在构建记录里查看每个源文件 `compiled` /
  `reused`（以及头文件 `recompiled` / `reused`）。

## 目录结构

```
app/
  main.py       FastAPI 路由（全量/增量提交、查询、下载、缓存、样例）
  models.py     Pydantic 模型（/docs 示例与字段别名兼容）
  builder.py    增量构建核心：快照/硬链接派生、缓存键、键级互斥、GCC、链接
  scanner.py    #include 扫描与 GCC 目录顺序解析（含注释/字符串剥离）
  storage.py    磁盘布局、路径/构建号安全校验、原子写、键级锁
  sample.py     内置样例工程
tests/
  selftest.py   11 个场景、97 项断言的端到端自测（含 4 个增量场景）
Dockerfile      gcc:14 + python3 + uvicorn
docker-compose.yml
```

数据布局（`DATA_DIR`，容器内为命名卷 `/data`）：

```
data/
  builds/<build_id>/{src,work,program,record.json}
    src/  全量=普通文件；增量=未改文件指向基准 src 的硬链接 + 增改新文件
  objects/<cache_key>/{object.o,meta.json}
```

## 增量提交 API

规范端点：`POST /api/builds/incremental`
（同一个 JSON 体也可直接 `POST /api/builds`，带 `base_build_id` 即按增量处理；
另有 `POST /api/builds/{base_build_id}/incremental` 与若干路径别名。）

请求体：

```json
{
  "base_build_id": "a1b2c3...（一次 succeeded 构建的 build_id）",
  "changes": [
    {"path": "src/main.c", "content": "// 只放新增或修改的文件"}
  ],
  "deleted_paths": ["inc_first/greet.h", "old_dir"],
  "include_dirs": ["include"],
  "cflags": ["-Wall", "-O2"],
  "program_name": "demo"
}
```

约定：

- `changes`（也接受 `files` 等别名）只放**新增/修改**文件；允许为空（纯删除或
  纯参数重算）。`changes` 还支持 `{ "路径": "内容" }` 的对象写法。
- `deleted_paths` 给要删除的文件或目录路径；目录按前缀整棵移除；删除不存在的
  路径不报错（记录在 `changes.deleted_missing`）。同一表项若同时出现在
  `changes` 与 `deleted_paths`，按“先删后增”处理（等同于重建该路径）。
- `include_dirs` / `cflags` / `program_name` **省略时继承基准构建记录里的
  参数**；显式给出（含空数组）则以本次为准。头文件解析与缓存键始终使用补全后
  的“本次参数”。
- 响应仍是 `202` + `BuildRecord`，新构建有独立 `build_id`，记录中额外带
  `base_build_id`、`incremental: true` 与 `changes` 合成摘要。

为兼容不同调用习惯，字段还接受常见别名：基准号 `parent_build_id` / `base_id` /
`from_build_id` / `base` 等；增改列表 `files` / `modified_files` /
`changed_files` 等；删除列表 `deletions` / `deleted` / `delete_paths` /
`remove_paths` 等。基准号也可用 query：`POST /api/builds?base_build_id=...`。

### 编译前失败（`202` 记录里的 `error_code`）

增量提交会在返回前同步做基准与合成预检，因此这类失败的**首个响应体就已经是
`status:"failed"`**，并可经 `GET /api/builds/{id}` 再查：

| `error_code` | 触发条件 |
| --- | --- |
| `base_not_found` | 构建号格式非法、无记录或记录不可读 |
| `base_not_succeeded` | 基准构建不是 `succeeded`（如 running/failed） |
| `base_source_missing` | 基准 `src/` 目录丢失，或其记录在案的文件在磁盘上缺失 |
| `path_conflict` | 合成后某路径既是普通文件又是另一个文件的父目录 |

这些记录的 `units` 为空，GCC 一次都不会被调用。路径穿越、绝对路径、重复文件
等**请求格式问题**仍按既有约定在提交时直接 `422`。

> 说明：本服务沿用“任何已受理构建都返回 202 + BuildRecord，失败体现在记录
> `status`”的既有约定（与编译失败一致）。若调用方更希望把基准/冲突错误当成
> HTTP 4xx 处理，可在路由层把对应 `BuildError` 子类映射为 404/409/422；
> 判定逻辑已集中在 `IncrementalBuilder.check_base` / `_plan_derivation`。

## 缓存键设计

每个编译单元的缓存键是对以下内容的 SHA-256：

| 组成 | 作用 |
| --- | --- |
| 编译器签名（`gcc --version`） | 编译器变化全部失效 |
| 源文件工程路径与内容哈希 | 源文件改动重编 |
| 解析后的头文件闭包 `[(工程路径, 内容哈希)]` | 直接/间接头改动重编；同名头抢先改路径也重编 |
| `include_dirs` 顺序、`cflags` | 搜索顺序与编译参数变化重编 |
| 缓存格式版本号 | 算法升级隔离旧缓存 |

增量构建在**完整派生快照**（硬链接 + 增改文件）上跑同一套解析与哈希，键的输入
不含 `base_build_id`、构建目录等派生信息。因此：

```
key(增量合成树 T, 参数 P) == key(全量提交树 T, 参数 P)
```

实测中等价全量提交会直接 `reused` 增量构建刚焐热的对象，反之亦然。

命中时把缓存对象硬链接（失败则拷贝）到构建私有 `work/` 目录再链接，
构建之间互不写对方目录。缓存发布用临时文件 + `os.replace` 原子替换，
失败路径完全不触碰缓存槽。

## API

| 方法/路径 | 说明 |
| --- | --- |
| `POST /api/builds` | 全量提交；请求体带 `base_build_id` 时为增量提交，202 返回 running/failed 记录 |
| `POST /api/builds/incremental` | 增量提交规范端点（同义路径 `/api/builds/increment`、`/api/incremental`、`/api/incremental-builds`） |
| `POST /api/builds/{base_build_id}/incremental` | 基准号放路径的增量提交，请求体可省略 |
| `GET /api/builds/{id}` | 查询状态与逐文件 `compiled`/`reused` 明细 |
| `GET /api/builds/{id}/download` | 下载成功构建的可执行文件（失败返回 409） |
| `GET /api/builds` | 构建列表 |
| `GET /api/cache` | 当前对象缓存条目 |
| `GET /api/sample` | 可直接 POST 的样例工程 |
| `GET /docs` | Swagger UI，可直接试编两种提交 |
| `GET /health` | 健康检查（含编译器签名） |

全量请求体示例：

```json
{
  "files": [
    {"path": "include/util.h", "content": "..."},
    {"path": "src/util.c", "content": "..."},
    {"path": "src/main.c", "content": "..."}
  ],
  "include_dirs": ["include"],
  "cflags": ["-Wall", "-Wextra", "-O2"],
  "program_name": "demo"
}
```

路径必须是工程内相对路径；绝对路径、`..` 越界、重复文件在提交时直接 422。

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
# 1) GET /api/sample 复制响应；2) POST /api/builds 粘贴执行全量构建并下载；
# 3) 用返回的 build_id 调 POST /api/builds/incremental 做增量提交；
# 4) 用新 build_id 调 GET /api/builds/{id} 与 .../download
```

缓存持久化在 compose 命名卷 `ci-cache` 中，`docker compose down` 后仍保留；
`docker compose down -v` 清空。增量硬链接都发生在同一 `/data` 卷内。

## 本地（无 Docker）运行与自测

```bash
python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000
python3 tests/selftest.py --spawn          # 自起临时服务跑全部场景
# 或对已运行的服务：
python3 tests/selftest.py --base-url http://127.0.0.1:8000
```

## 实测结果

环境：Debian 12 / GCC 12.2.0 / Python 3.11.2 / FastAPI 0.165.0 /
uvicorn 0.54.0 / Pydantic 2.14.4 / httpx 0.28.1（测试用虚拟环境）。

`python3 tests/selftest.py --spawn` 连续多次结果均为
**97 passed, 0 failed**（原 37 项全部保留通过，新增 60 项），覆盖 11 个场景：

1. **样例首编/下载/复用**：首编两个单元均 `compiled`，产物 `result=42`；
   原样重提全部 `reused` 且缓存键不变；
2. **部分重编**：只改 `main.c`，`main.c` 重编、`util.c` 复用，产物 `v2=2`；
3. **间接头变更**：`app.c → a.h → b.h`，只改 `b.h` 即触发 `app.c` 重编，
   输出由 `2` 变 `41`；
4. **同名头抢先**：新增 `inc_first/greet.h` 后解析路径改变并重编，输出
   `A → FIRST`；恢复后重新复用最初缓存；
5. **失败缓存存活**：语法错误构建 failed、带 GCC stderr，缓存槽零变化，
   回退好源码后全部 `reused`；
6. **并发去重**：8 个相同构建并发，仅 2 个对象真正编译、其余 14 个复用；
7. **快照隔离**：5 份不同源码并发，产物与提交一一对应；
8. **增量缓存键对等 / 硬链接共享 / 基准不变（21 项）**：空增量全部 `reused`、
   参数自动继承、缓存键与全量逐一相等；未改文件与基准 `st_ino/st_dev` 相同且
   `nlink≥2`，`changes.linked_from_base=3`；别名请求（`base` + dict 形
   `changes` + `deletions`）可用；只改 `main.c` 时 `main.c compiled`、
   `util.c reused`，增改文件是新 inode；等价全量提交与增量键完全相同并直接
   `reused` 增量焐热的对象；基准产物与磁盘内容始终不变；
9. **并发派生隔离（9 项）**：6 个请求从同一基准并发派生、各自改同一头为不同
   值并加独有 marker，6 个产物分别输出 `cd=100..105`；每个派生的未改 `main.c`
   共享基准 inode、修改的 `h.h` 是新 inode；每个快照只看得到自己的 marker；
   基准头仍是 `V 0`、基准产物仍输出 `cd=0`；
10. **删除同名抢先头（14 项）**：先建解析到 `inc_a/greet.h`（输出 A）的原始
    构建，再用 `inc_first/greet.h` 抢先（FIRST）；增量删除 `inc_first` 目录并
    恢复 `-I ["inc_a","inc_b"]` 后，依赖重新解析到 `inc_a/greet.h`，缓存键与
    原始构建完全一致并直接 `reused`，输出回到 A；只删文件、保留三个 `-I`
    目录也会重新解析，且其键等于“同合成树 + 同参数”的全量提交；
11. **基准缺失 / 合成冲突 / 422（16 项）**：未知基准号 → 即刻
    `failed/base_not_found` 且无单元；从 failed 构建派生 →
    `base_not_succeeded`；删除基准 `src/` 目录或单个在案文件后派生 →
    即刻 `failed/base_source_missing`、`units=[]`；
    “把目录路径 `include` 写成文件”和“基准文件 `flat` 下新增 `flat/x.h`”
    两个方向均 `path_conflict` 且无单元；路径穿越、删除绝对路径、空全量体、
    非法构建号均在提交时 `422`；所有失败后同一基准仍可正常空增量派生并全部
    `reused`。

另用手工 HTTP 调用验证：派生构建可再作为基准形成链式增量（H0→H1→H2），
三层 `h.txt` 各自独立、基准保持 H0；`POST /api/builds/{id}/incremental`
支持有体/空体；query 形式 `?base_build_id=` / `?base=` 与
`parent_build_id`/`modified_files`/`flags` 等别名均可用；`/docs` 200、
`/openapi.json` 正常生成全部模型。

## Docker Compose 实测说明（环境限制）

本开发沙箱中**没有 `docker`/`docker compose` 可执行文件、没有
`/var/run/docker.sock`，当前为非 root 用户且用户命名空间
（`unshare -Ur`）被禁用，因此无法实际 `docker compose up --build`**。
已完成的等效核对：

- `docker-compose.yml` 通过 YAML 解析，服务名/构建上下文/`8000:8000`
  端口/命名卷 `ci-cache:/data` 配置无误；`Dockerfile` 仅 `COPY app` 且
  本次未新增第三方依赖；
- 用 Compose 的容器启动命令等价物
  （`uvicorn app.main:app --host 0.0.0.0 --port 8000`，`DATA_DIR` 指向本地
  目录、`CC=gcc`）实际启动服务，并通过 `/docs` 所用的同一 HTTP/JSON 接口
  完成了全量与增量两种提交、状态轮询和程序下载运行（见上节自测）。

在装有 Docker 的机器上按上文 `docker compose up --build` 即可复现；
容器内为 GCC 14，缓存键中的编译器签名会与本机 GCC 12 不同，属预期失效隔离。

## 余项与已知限制

- **未在本机真正运行 Docker Compose**（守护进程/权限不可用），只做了配置核对
  与等价 uvicorn 实测，见上节；
- 增量基准完整性以基准 `record.json` 的 `files` 清单为准；若有人绕过 API
  同时删除基准文件并篡改记录，不在威胁模型内；
- 硬链接共享要求基准与派生目录位于同一文件系统（默认都在 `DATA_DIR/builds`
  下，Compose 中同属 `/data` 卷）；`os.link` 失败时自动退化为拷贝，正确性
  不变，只是不再共享磁盘块；
- 删除目录按路径前缀匹配；不支持 rename 检测（重命名 = 删除旧路径 + 增改
  新路径）；
- 扫描器不做宏展开，`#include` 由宏拼接产生的情况不支持（条件分支保守全扫）；
- 源码以 UTF-8 文本接收，未支持二进制文件/预编译头；
- 对象缓存无 TTL 与容量淘汰，长期运行需外部清理任务（`data/objects` 可安全
  整目录删除，下次构建自动重建）；
- 未做鉴权与配额，定位为受信网络内的内部 CI 组件；
- 链接固定使用驱动编译器（`gcc *.o -o program`），暂不支持自定义链接参数/
  静态库归档。
