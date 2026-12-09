# FW 薄库打包服务（GNU ar Thin → 普通 `.a`）

固件联调离开 CI 构建目录后重跑已通过链接时，GNU ar **薄库**（thin archive，魔数
`!<thin>\n`）里只保存成员头和外部对象路径，真正的 `.o` 仍留在构建机上。本服务用
FastAPI 提供一个打包接口：

- 请求指定**本地构建目录内**的入口 `.o` 和一个 GNU ar 薄库；
- 分析原链接的符号取用闭包，**只收录原链接实际取用的成员**，输出一个**普通（胖）
  `.a`**；
- 成员顺序**沿用原薄库中的记录顺序**（未取用成员被过滤，其余相对顺序不变）；
- 不同路径下的**同名对象**（如 `obj/d1/util.o` 与 `obj/d2/util.o`）两条记录都保留，
  内容各自原样入库；
- 把原构建目录整体移走后，用“同一入口对象（新位置）+ 新库”重新链接，样例程序
  输出与原链接**逐字节一致**；
- 遇到**坏魔数、成员记录截断、链接所需对象缺失**等情况，返回带**出错偏移或路径**的
  结构化 JSON 错误，本次不产出库；服务无状态，随后的正常请求（含小库）照常成功；
- **大库限额修复（本次改动）**：打包链路改为“符号分析不持有对象字节 + 归档流式落盘
  + `FileResponse` 分块发送”，1 MiB 拷贝缓冲、64 KiB 发送块；在 **128 MiB 地址空间
  上限（`RLIMIT_AS`/`ulimit -v`）**下交付实际取用约 **160 MiB** 的普通 `.a`，进程
  峰值虚拟内存约 60 MiB、峰值临时磁盘约 160 MiB；
- 用 **Docker Compose** 启动（`api` 默认即以 128 MiB AS 上限运行并带 glibc arena
  调优），镜像内带完整 GNU 工具链；附小型样例、**160 MiB 大夹具与限额基准脚本**、
  可复制的 **本地 API 示例** 和一键端到端校验。

---

## 1. 目录结构

```
/workspace
├── Dockerfile                     # debian:bookworm-slim + gcc/binutils + Python 依赖
│                                  # 新增 PACK_STAGE_DIR / MALLOC_ARENA_MAX=1
├── docker-compose.yml             # api（带 128MiB AS 上限包装）+ verify + large-bench profile
├── requirements.txt               # 固定版本依赖闭包（与实测一致）
├── .dockerignore / .gitignore
├── scripts/
│   ├── verify_host.sh             # 本机起 uvicorn 并跑全套 77 项小样本 E2E
│   ├── verify_compose.sh          # docker compose 构建/启动 + 容器内验证器
│   └── run_large_bench.sh        # 160MiB 夹具 + 128MiB 限额大库基准/重链/故障证据
├── service/
│   └── app/
│       ├── main.py                # FastAPI 路由、FileResponse 流式下载、错误处理、启动清理
│       ├── packager.py            # 路径 confinement、符号闭包、流式 staging、manifest/SHA
│       ├── arfmt.py               # GNU ar 薄/胖库解析器 + 流式/内存普通 .a 写入器
│       ├── elfread.py             # 纯 stdlib ELF 解析（含只读符号表的流式文件解析）
│       ├── errors.py              # 结构化错误类型与错误码
│       └── cli.py                 # 同一核心的命令行入口（直接流式写 --out）
├── service/tests/test_core.py     # 10 个 unittest（格式字节 + 流式等价 + gcc/ar 集成 + staging）
└── samples/
    ├── src/                       # 小型样例 C 源码（间接链、同名 util、负例入口）
    ├── tools/
    │   ├── make_negative_fixtures.py   # 字节级构造坏魔数/截断/非 ELF 负例
    │   ├── make_large_fixture.py       # GNU 工具链生成 ~160MiB 大薄库与两类大库故障件
    │   └── run_large_bench.py           # 限额基准 + 哈希/顺序/重链/故障/恢复 25 项检查
    ├── api_examples.sh            # 可复制的 curl 本地 API 示例（含错误与恢复）
    ├── make_samples.sh            # 编译 + ar 建薄库 + 原始链接 + 捕获期望输出
    ├── verify_e2e.py              # 对活的 HTTP 服务跑 77 项端到端检查
    ├── expected/                  # 原始小样例链接的标准输出
    ├── build/                     # 小样本构建树（脚本生成，gitignore）
    ├── large-build/               # 160MiB 大夹具构建树（脚本生成，gitignore）
    └── work/  work-large/         # E2E 报告、基准报告、证据日志、下载产物（gitignore）
```

## 2. 用 Docker Compose 启动（交付路径）

```bash
# 构建并后台启动 API。compose 给 api 的启动命令包了一层 sh：
#   若 AS_LIMIT_KB 非空且非 0，则 `ulimit -v "$AS_LIMIT_KB"`（默认 131072 = 128MiB）
# 然后 exec uvicorn；同时设置 MALLOC_ARENA_MAX=1、PACK_STAGE_DIR=/tmp/fw-pack-stage。
docker compose up --build -d api

# 健康检查 / 接口文档
curl -s http://localhost:8000/healthz | python3 -m json.tool
# 浏览器打开 http://localhost:8000/docs

# 容器网络内跑全套小样本（重建样例 -> API -> 移走构建目录 -> 重链比对 -> 负例）
docker compose --profile verify run --rm verifier
# 或一条命令：
bash scripts/verify_compose.sh

# 160MiB 大库限额基准（一次性容器，内部自行以 RLIMIT_AS=128MiB 启动被验 API，
# 重建大夹具、跑全部校验并把 bench_report.json 写到宿主 ./samples/work-large/）
docker compose --profile large-bench run --rm large-bench

# 想取消 api 的地址空间上限（例如在没有该限制的 CI 上）：
AS_LIMIT_KB=0 docker compose up -d api
# 改限额：AS_LIMIT_KB=262144 docker compose up -d api
```

Compose 布局：

- `api`：代码在镜像 `/app/app`，`BUILD_ROOT=/samples/build`，把宿主 `./samples`
  **只读**挂载到 `/samples`；另把 `./samples/work-large/stage` 读写挂载到
  `/tmp/fw-pack-stage`（流式暂存目录，也便于从宿主观测临时磁盘峰值）；端口
  `${API_PORT:-8000}:8000`，带 `/healthz` 健康检查；
- `verifier`（`verify` profile）：同一镜像，`depends_on: api(service_healthy)`，
  `./samples` 读写挂载，`PYTHONPATH=/app`，跑 `samples/verify_e2e.py`；
- `large-bench`（`large-bench` profile）：同一镜像，`./samples` 读写挂载，在容器内
  运行 `samples/tools/run_large_bench.py --repo-root /samples`（spawn 模式自带限额
  服务与采样），报告落在 `./samples/work-large/bench_report.json`。

接入自己的构建树：把构建目录挂载到容器内某路径并设置 `BUILD_ROOT=<该路径>`；请求中的
`entry` / `thin_archive` 用相对该根的路径（或根内绝对路径）。若要用大夹具那种独立根，
可参照 `scripts/run_large_bench.sh` 的 spawn 方式直接指定 `BUILD_ROOT`。

## 3. 本机直接运行（本次开发与实测环境）

需要 Python 3.10+ 与 GNU 工具链（`gcc`、`ar`、`nm`，本环境为 Debian 12 的
gcc 12.2.0 / binutils 2.40，与 Docker 镜像基线一致），以及 `requirements.txt`
中的 FastAPI 栈。

```bash
python3 -m pip install --user -r requirements.txt   # 或 venv / --target

bash samples/make_samples.sh                         # 生成 samples/build 与 expected/

# 终端 A：启动服务（建议同样加上限额与 arena 调优，复现生产约束）
MALLOC_ARENA_MAX=1 BUILD_ROOT=$PWD/samples/build \
PYTHONPATH=$PWD/service python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000

# 终端 B：
python3 samples/verify_e2e.py --base-url http://127.0.0.1:8000   # 77 项
WITH_LARGE=0 bash samples/api_examples.sh                        # curl 示例（小样本）
```

一键脚本（自动启停 uvicorn）：

```bash
# 小样本全套 77 项（本沙箱系统 Python 无 pip，Web 栈装在 /tmp/pydeps）
PYTHONPATH=/tmp/pydeps MALLOC_ARENA_MAX=1 bash scripts/verify_host.sh

# 大库限额全套证据：自动生成 160MiB 夹具 -> 以 ulimit -v 131072 启动固定后的服务
# -> 25 项检查 + 重链 + 故障/恢复 + 耗时/磁盘/内存采样 -> samples/work-large/bench_report.json
bash scripts/run_large_bench.sh
```

不经过 HTTP 也可以直接用同一核心（CLI 现在也是流式写文件，限额下实测峰值
VmSize ≈ 25 MiB）：

```bash
PYTHONPATH=service python3 -m app.cli \
  --build-root samples/large-build \
  --entry entry_large.o \
  --thin lib/lib_large_thin.a \
  --out samples/work-large/packed_cli.a \
  --manifest samples/work-large/packed_cli.manifest.json
```

## 4. HTTP 接口契约

### `POST /api/v1/package`（兼容别名 `POST /package`）

请求体：

```json
{
  "entry": "main.o",
  "thin_archive": "lib/libfw_thin.a",
  "output_name": "packed.a"
}
```

- `entry`：入口 `.o`，相对 `BUILD_ROOT` 或位于其下的绝对路径；必须是文件且后缀 `.o`；
- `thin_archive`：GNU ar 薄库（同时接受普通胖库输入并按同样规则子集化）；
- `output_name`：可选，仅用于 `Content-Disposition` 文件名，会做消毒。

路径安全：拒绝 NUL；所有路径经 `Path.resolve()` 后必须仍在 `BUILD_ROOT` 内，
`../../etc/passwd` 之类越界返回 `path_outside_build_root`。

**成功响应 `200`**：

- `Content-Type: application/x-gnu-ar`；
- 响应体即普通 GNU ar 胖库字节（魔数 `!<arch>\n`，内含重新生成的 `/` 符号索引与
  `//` 长名表），由暂存文件经 `FileResponse` 以 64 KiB 分块发送，可直接
  `gcc entry.o packed.a -o prog`；
- 响应头：
  - `X-Pack-Member-Count`：收录成员数；
  - `X-Pack-Archive-Sha256`：**响应体全部字节的 SHA-256**（与收到的库字节一致）；
  - `X-Pack-Manifest-B64`：完整清单 JSON 的 base64url 编码；
  - `X-Pack-Stage-Seconds`：服务端选择+流式打包（不含网络发送）耗时秒数；
  - `Content-Disposition: attachment; filename="..."`、`Cache-Control: no-store`。
- 归档先写入 `PACK_STAGE_DIR`（默认 `/tmp/fw-pack-stage`）下的
  `fwpack-*.a` 临时文件，响应发送完成后由后台任务删除；服务启动时清理超过 1 小时的
  残留暂存文件。

Manifest 关键字段（`output.sha256` 与响应头/响应体三者一致）：

```json
{
  "schema": "fw-thin-packager-manifest/1",
  "input_kind": "thin",
  "entry": {"path": ".../build/main.o", "undefined_symbols": ["fw_run", "printf"]},
  "output": {"format": "gnu-ar", "kind": "fat", "member_count": 6,
             "size_bytes": 18010, "sha256": "c35e6c0d…d58e", "streaming": true},
  "members": [
    {"order": 0, "name": "../obj/d2/util.o",
     "source_path": ".../build/obj/d2/util.o",
     "build_relative_path": "obj/d2/util.o",
     "archive_offset": 372, "record_size_field": 2728, "object_size": 2728,
     "sha256": "5dec9659…", "symbols": ["util_d2"], "pulled_by": ["util_d2"],
     "extraction_pass": 2}
  ],
  "excluded": [{"name": "../obj/extra/unused.o", "reason": "...", "available": true}],
  "closure": {"extraction_order": ["..."], "output_order": ["..."]}
}
```

### `POST /api/v1/analyze`（别名 `/analyze`）

与 `/package` 相同的请求；走同一条有界流式打包通道生成完整清单（含每个成员与输出的
真实 SHA-256），但暂存归档立即删除、**不返回二进制**。

### `GET /healthz`（别名 `/health`）

返回 `status`、`version`、`build_root`、`build_root_exists`、`stage_dir`、
`stage_dir_writable` 以及 `ar/gcc/nm/readelf` 路径与版本。

### 错误格式

所有预期失败返回 `4xx` 与统一信封，**响应体不是归档、不带归档哈希头**，并尽量给出
位置/路径；任何未预期异常也由兜底处理器返回 `500` JSON
（`code=packaging_internal_error`）并记录日志，进程继续服务后续请求：

```json
{
  "error": {
    "code": "archive_truncated",
    "message": "member record header truncated at archive offset 68 ... need 60 ... only 30 remain",
    "location": {"type": "archive_offset", "offset": 68, "needed_bytes": 60,
                 "available_bytes": 30, "record_stage": "header"},
    "details": {}
  }
}
```

| `code` | HTTP | 触发条件 | `location` 关键信息 |
|---|---|---|---|
| `bad_request` | 400 | 请求体/字段非法、入口不存在或后缀不对、`BUILD_ROOT` 缺失 | `path` |
| `path_outside_build_root` | 422 | 请求路径或薄库成员解析后逃出构建根 | `path` / `requested` / `archive_offset` |
| `archive_bad_magic` | 422 | 归档前 8 字节既非 `!<arch>\n` 也非 `!<thin>\n`（含文件过短） | `offset=0`、`actual_magic_hex` |
| `archive_truncated` | 422 | 60 字节成员头读不全、头/表/成员数据声明长度超出文件（**含薄库尾部记录被截断**） | `offset`、`needed/available`、`record_stage` |
| `archive_bad_member_record` | 422 | 头结束符不是 `` `\n ``、数值字段不可解析、`/offset` 长名引用越界 | 头内偏移、`actual_*` |
| `archive_format_error` | 422 | 符号表/长名表结构非法、输出超出 32 位索引范围 | `offset` / `field` |
| `object_invalid` | 422 | 成员/入口不是合法 ELF 或 `e_type != ET_REL`（含把文本/归档当对象、打包期间文件变化） | 成员 `path`、`offset`、`actual_magic_hex` |
| `required_object_missing` | 422 | 闭包选中的薄库成员其 backing `.o` 不存在（**含最后一个必用对象缺失**） | `path`（缺失对象路径）、`archive_offset`、`member_name`、`required_symbols` |
| `packaging_internal_error` | 500 | 未预期异常兜底（正常限额下不应出现） | 空 `location` |

一次失败不会影响下一次请求：E2E 验证器在整批负例（含大库两类故障）后都做了恢复请求。

## 5. 实现要点

### 5.1 薄库记录级解析（`service/app/arfmt.py`）

- 严格按 GNU ar 布局走查：8 字节魔数 → 每条记录 60 字节头
  （`name[16] mtime[12] uid[6] gid[6] mode[8] size[10] fmag[2]`，ASCII 左对齐
  空格填充，末两字节必须是 `` `\n ``）；
- 名字三种形态：内联 GNU 短名 `foo.o/`、特殊成员 `/`（符号索引）与 `//`（长名表）、
  长名引用 `/<偏移>`；
- **thin 普通成员只有 60 字节头**，`size` 是外部文件大小，后面不跟数据也不做对齐；
  `/`、`//` 等特殊成员数据仍内联；fat 成员数据按 `size` 读取并跳过奇数字节填充；
- 任何短读/坏标记都在报错里给出**记录起始偏移、头内字段偏移、已有/需要字节数**；
- 解析 GNU 32 位 `/` 符号索引（大端计数、大端成员头偏移数组、NUL 符号名），建立
  “成员头偏移 → 该记录提供的符号名”映射，使**文件已缺失的成员**也能参与链接判断；
- 写入器生成标准胖库：胖魔数 + 自算 `/` 索引（每个符号的偏移指向其成员头）+ `//`
  长名表 + 逐条成员头与内容（奇数补 `\n`）。成员名按原记录原样写回，同名不同路径
  的两条记录天然可区分。

### 5.2 ELF 对象与符号（`service/app/elfread.py`）

纯标准库解析 ELF32/ELF64、小端/大端，校验 `\x7fELF` 与 `e_type == ET_REL`；遍历
`SHT_SYMTAB` 与其关联字符串表，取出 `STB_GLOBAL/STB_WEAK` 且已定义（含
`SHN_COMMON` tentative）的符号作为“提供集”，以及 `SHN_UNDEF` 的全局符号作为“需求集”。
提供两条入口：`parse_elf_bytes`（内联数据）与 **`parse_elf_file`/`parse_elf_stream`
（按偏移只读 ELF 头、节头表、节名字符串表与符号表/字符串表）**——多 MiB 的标定数据
节不会被读进内存。解析与机器架构无关（x86/ARM/RISC-V 的 `.o` 都能读符号），另检测
`.llvmbc` 段。

### 5.3 链接闭包与顺序（`service/app/packager.py`）

复刻静态归档在单次链接中的取用结果：

1. 以入口对象的未定义全局符号为初始需求集；
2. 每轮**按库内记录顺序**扫描尚未选中的成员；其提供集与当前需求集相交即选中，
   并把该成员的未定义符号并入需求；
3. 迭代到不动点——间接引用链、以及“被依赖成员在库中排在前面/后面”的反向引用都能
   覆盖（大夹具里 `hub` 在首、40 个块在后；小样本里 `main → top(末位) → mid → leaf
   (首位)` 的乱序链也被完整取齐）；
4. 输出时把选中成员**按其在原库中的记录顺序**排列（manifest 另给 `extraction_order`
   供与 `ld --trace` 对照）；
5. 缺失成员若被闭包选中 → `required_object_missing` 并给出解析后的对象路径；
   未被需要的缺失记录不影响打包；现存成员一律先做 ELF 合法性校验。

路径解析照顾 GNU ar 的实际编码：`ar rcT lib/t.a obj/x.o`（在构建根执行、归档在子目录）
会把成员名**按归档目录重基**为 `../obj/x.o`；因此成员路径依次尝试
`归档目录/<记录名>`（规范编码）与 `BUILD_ROOT/<记录名>`（其他工具回退），绝对名直接
使用；最终路径必须仍在 `BUILD_ROOT` 内。

### 5.4 大库限额的流式打包（本次修复核心）

事故前的实现把每个选中成员的 `read_bytes()` 结果保存在 `MemberPlan.content` 里
（全部成员常驻），随后 `write_fat_archive` 又用 `bytearray` 拼出整库并
`bytes(out)` 再复制一份；160 MiB 闭包的峰值是数倍于 160 MiB 的虚拟/常驻分配，在
`ulimit -v 131072` 下于读取第一个/前若干个大对象时抛 `MemoryError`，FastAPI 兜底
前返回纯文本 `500`（复现证据见 `samples/work-large/repro_before_fix/`）。

修复后的数据流（**选择与搬运分离、全程分块、不落内存大对象**）：

1. `select_package()` 只做路径解析、有界 ELF 符号解析和不动点闭包；`MemberPlan`
   不再持有薄库成员字节（fat 内联成员除外，其载荷本就在解析镜像中）；
2. `arfmt.build_archive_layout()` 只根据名字/符号/**文件实际大小**计算各表与成员头
   偏移（表本身都很小）；`write_streaming_archive(fh, entries, copy_payload)` 先写
   魔数与 `/`、`//` 表，再逐条写 60 字节头并回调复制载荷；
3. `packager.stage_package()` 在 `PACK_STAGE_DIR` 创建临时 `.a`，用
   `_HashingSink` 包住文件句柄：每个选中成员以 **1 MiB 块**从 backing `.o`（或内联
   字节）原样拷入，同时更新**成员 SHA-256** 与**整库 SHA-256**；拷贝字节数与
   `stat`/记录大小不一致会报 `object_invalid`（请求期间输入不变是正常前提，也顺带
   检测并发改动）；
4. manifest 在流式构建中填齐每个成员的 `sha256/object_size` 与输出
   `size_bytes/sha256`；`main.py` 用 `FileResponse` 发送暂存文件（64 KiB 发送块、
   支持 Range），响应头 `X-Pack-Archive-Sha256` 即写入时哈希，与收到的字节逐位一致；
   响应完成后 `BackgroundTask` 删除暂存文件；
5. CLI `package_to_file()` 走同一函数直接写 `--out`；`packager.analyze()`
   （内存 `BytesIO` 版）保留给单元测试与小规模调用；HTTP `/analyze` 也改走
   `stage_package` 后立即删文件，保证该接口在大库下同样有界；
6. 运行时调优：glibc 多线程下每个新 malloc arena 会预留约 64 MiB 虚拟堆，实测默认
   行为会把服务 `VmPeak` 推到 126 MiB（距 128 MiB 上限仅约 5 MiB）；设置
   `MALLOC_ARENA_MAX=1` 后 `VmPeak` 降到 **61 MiB**（RSS 峰值约 45 MiB）。该变量已
   写入 Dockerfile、compose `api`/`large-bench` 与基准驱动的子进程环境。

> 内存实测（同一 160 MiB 夹具）：CLI 核心进程 `max VmSize ≈ 25.3 MiB / RSS ≈ 20 MiB`；
> 完整 uvicorn 服务在 128 MiB AS 上限下 `VmPeak ≈ 61 MiB / VmHWM RSS ≈ 45 MiB`。

## 6. 附带样例与夹具（`samples/`）

### 小型样例（`bash samples/make_samples.sh`）

| 样例 | 入口 | 薄库与记录顺序（⇒ 实际收录） | 原始程序输出 |
|---|---|---|---|
| 间接引用 | `main_indirect.o` | `lib/lib_indirect_thin.a`：`chain/top`、`extra/unused`、`chain/leaf`、`chain/mid` ⇒ 收录 `top→mid→leaf` 链 3 个，丢弃 `unused` | `INDIRECT result=111` |
| 同名对象 | `main_samename.o` | `lib/lib_samename_thin.a`：`obj/d2/util.o`、`obj/d1/util.o`（basename 都是 `util.o`，分别 `util_d2=2000`、`util_d1=1000`）⇒ 两条都收 | `SAMENAME result=1000 2000` |
| 综合旗舰（移动目录验证） | `main.o` | `lib/libfw_thin.a` 共 7 条记录，交错放置同名对、三级链、枢纽 `fw_indirect` 与一个位于中间的未用成员 ⇒ 收录 6 个、按原序输出 | `FW_DEMO result=3111` |
| 坏魔数（负例） | `main.o` | `lib/bad_magic.a`（首 8 字节 `BADMAGIC`） | API `archive_bad_magic @offset 0` |
| 截断薄库（负例） | `main.o` | `lib/truncated_thin.a`（第二条 60 字节头只写 30 字节，offset 68）；验证器另对真库每个记录头生成 36 个切点 | `archive_truncated` 带偏移 |
| 所需对象缺失（负例） | `main_missing.o` | `lib/libmissing_thin.a` 由真实 `obj/ghost/ghost.o` 建库后**删除该对象**，库内 `/` 索引仍有 `ghost_fn` | `required_object_missing`，路径含 `obj/ghost/ghost.o` |
| 成员坏魔数（负例） | `main.o` | `lib/libbadobj_thin.a` 指向纯文本 `obj/bad/bad.o` | `object_invalid`，路径含 `obj/bad/bad.o` |

`samples/verify_e2e.py` 对**活的 HTTP 服务**执行 77 项检查：重建样例 → 三场景请求/
清单/逐成员 SHA-256/`ar t`/`nm -s`/原地重链比对 → 与 `gcc -Wl,--trace` 真实取用
记录对拍 → 把 `samples/build` 重命名后用移动后的 `main.o` 与 `packed_fw.a` 以直接
路径和 `-L -lpacked` 两种方式重链比对 → 全部负例与 36 个切点 → 错误批后恢复请求；
报告写 `samples/work/e2e_report.json`。

### 160 MiB 大夹具（`python3 -I samples/tools/make_large_fixture.py`）

- 40 个标定块对象 `blocks/calib_block_00.o … calib_block_39.o`，每个用 GNU as
  `.incbin` 嵌入**恰好 4 MiB** 的确定性载荷（块对象合计 **160.0 MiB**，
  167,760,960 字节），各导出 `calib_data_NN`（数据）与 `calib_len_NN`（`.quad`
  长度）两个全局符号；
- 枢纽 `calib_hub.o` 的 `calib_run()` 在运行时把 40 个块接入表并对全部
  167,772,160 字节做 FNV-1a-64 校验；入口 `entry_large.o` 只调用 `calib_run()`；
- `lib/lib_large_thin.a` 用 `ar rcT` 建立，记录顺序为 `calib_hub.o` 后接 40 个块
  （5 KiB 薄库）；原始链接程序输出
  `LARGE_CALIB blocks=40 bytes=167772160 sha=6b874fb2bb8bc383`；
- 两个任务点名的故障件：
  - `lib/lib_large_tail_truncated.a`：好库在**最后一条记录头（起始 offset 5082）
    只保留前 30 字节**处截断，切点 5112；
  - `lib/lib_large_missing_last.a`：最后一条记录指向专用副本
    `missing/calib_block_39.o`，建库后删除该对象（库索引仍含
    `calib_data_39/calib_len_39`，末记录头 offset 5084）；
- 另有 `lib/lib_small_recover.a` + `small/entry_small.o`（期望
  `SMALL_RECOVERY result=42`）用于故障后的恢复下载/重链。

`samples/tools/run_large_bench.py`（或 `scripts/run_large_bench.sh`）对该夹具跑
24–25 项检查并把全部指标写入 `samples/work-large/bench_report.json`。
`samples/api_examples.sh` 提供逐条 curl 示例（默认打 `http://127.0.0.1:8000`，
`API_BASE` 可改；大库第 7 段用 `WITH_LARGE=1` 且需服务 `BUILD_ROOT` 指向
`samples/large-build`）。

## 7. 本次改动的实跑结果（本环境真实执行）

执行环境：Linux x86_64（内核 6.8，Debian 12 基线），gcc 12.2.0、GNU ar/binutils
2.40、Python 3.11.2；Web 栈为 `requirements.txt` 固定的 FastAPI 0.115.6 /
Starlette 0.41.3 / Pydantic 2.14.4 / Uvicorn 0.34.0。本沙箱系统 Python 无 pip/
ensurepip 且无 root，故用官方 `pip.pyz` 把固定依赖装到 `/tmp/pydeps`，以
`PYTHONPATH=/tmp/pydeps:/workspace/service` 运行；这与 Docker 镜像内
“site-packages + `/app/app`”布局等价。

### 7.1 修复前复现（旧代码 + 128 MiB 地址空间上限）

用改动前的 `service/app` 启动 uvicorn，子进程加 `ulimit -v 131072`
（`/proc/<pid>/limits` 确认 `Max address space = 134217728`），对大薄库发
`POST /api/v1/package`：

```
HTTP_STATUS=500  TIME=0.235s  SIZE_DOWNLOAD=21
HTTP/1.1 500 Internal Server Error
Internal Server Error
...
File "/workspace/service/app/packager.py", line 206, in analyze
    content = resolved.read_bytes()
MemoryError
```

即任务描述的“下载离线链接库 HTTP 500”。证据存档：
`samples/work-large/repro_before_fix/old_capped_server.log`（完整 traceback）、
`old_500_headers.txt`、`old_500_body.txt`。

### 7.2 单元测试

`PYTHONPATH=service python3 -m unittest discover -s service/tests` →
**`Ran 10 tests ... OK`**。新增：流式写入器与内存写入器逐字节等价（7 字节分块、
奇偶成员）、`stage_package` 落盘文件的 SHA 与 manifest/响应头口径一致、暂存文件
响应后可清理、`package_to_file` 产物哈希自洽，以及既有真实 gcc/ar 集成与移动目录
重链用例。

### 7.3 小样本全量 E2E（改动后代码）

`PYTHONPATH=/tmp/pydeps MALLOC_ARENA_MAX=1 bash scripts/verify_host.sh` →
**`E2E RESULT: ALL 77 CHECKS PASSED`**，退出码 0；`samples/work/e2e_report.json`
为 `77/77`、`failures=[]`，`samples/work/verify_host_fixed.log` 为完整日志，
`samples/work/uvicorn.log` 无 Traceback、关停干净。三个小场景输出仍为
`INDIRECT result=111`、`SAMENAME result=1000 2000`、`FW_DEMO result=3111`；
移动 `samples/build` 后的直接路径与 `-l` 重链均比对一致；36 个切点与全部负例通过，
错误批后恢复请求 200（6 成员）。

### 7.4 160 MiB 大库 + 128 MiB 限额基准（修复后）

`bash scripts/run_large_bench.sh`（驱动以 `RLIMIT_AS=134217728` 启动被验 uvicorn，
`MALLOC_ARENA_MAX=1`，20 ms 级采样磁盘/进程指标）→ 含夹具重建的规范跑
**`BENCH REPORT: 25/25 checks passed`**（`--skip-generate` 复跑为 24/24）。
结构化结果见 `samples/work-large/bench_report.json`，历次原始日志/报告存于
`samples/work-large/evidence/`。关键实测（字节数、SHA、内存/磁盘峰值在各次跑中稳定；
耗时随本共享沙箱负载波动）：

| 指标 | 实测值 |
|---|---|
| 实际取用对象 | 41 个成员（hub + 40 × 4 MiB 块），块对象合计 160.0 MiB（167,760,960 B） |
| 产出普通 `.a` | 167,826,894 B = **160.05 MiB**，魔数 `!<arch>\n`，`ar t` 41 条、`nm -s` 正常 |
| 归档 SHA-256 | `890b3ad3aff22da92a4f8c37b672ba71a177e55fc39af8ee72d068403dee5335`（响应头 = 收到字节 = manifest 三处一致；夹具确定性生成，多次跑相同） |
| 下载耗时（HTTP 全程，loopback） | 空闲复跑 **4.74 s**（服务端 `X-Pack-Stage-Seconds` 打包 2.56 s，约 34 MiB/s）；含夹具重建/主机繁忙的规范跑 8.28 s（打包 5.28 s，约 19 MiB/s）；区间 3.6–8.3 s |
| 峰值临时磁盘占用 | **160.05 MiB**（表观 167,826,894 B；`st_blocks` 167,833,600 B ≈ 160.06 MiB；同一时刻仅 1 个暂存文件，响应后删除） |
| 限额服务进程内存 | AS 上限 131,072 kB；各次 tuned 跑 `VmPeak` 恒为 **61,288 kB（≈ 59.9 MiB）**、`VmHWM RSS ≈ 45.3 MiB`、峰值 RSS ≈ 45.7 MiB |
| 对照：不设 `MALLOC_ARENA_MAX` | 同样 24/24、3.61 s，但 `VmPeak=126,132 kB`（≈123.2 MiB，余量约 4.8 MiB）；报告存档 `evidence/bench_report_default_arena_run24of24.json` |
| CLI 核心（同限额） | `max VmSize=25,932 kB`（25.3 MiB）、`max RSS=20,192 kB` |

清单/字节正确性：manifest 成员顺序 == 薄库记录顺序（41 条全选）；逐成员
“下载归档内数据 SHA == manifest `sha256` == 源 `.o` SHA”全部相等；清单中
`output.sha256` 与 `X-Pack-Archive-Sha256` 和下载文件哈希一致。

**联调机重链证明**：在 `samples/work-large/integration/direct/` 只放
`entry_large.o` 与下载的 `packed_large.a`（目录内无构建树、无大对象），
`gcc entry_large.o packed_large.a -o calib_prog` 成功，运行输出与原始薄库链接
逐字节相同：

```
LARGE_CALIB blocks=40 bytes=167772160 sha=6b874fb2bb8bc383
```

在 `integration/dashl/` 用 `gcc entry_large.o -L libdir -lcalib`（库改名
`libcalib.a`）同样链接成功、输出相同。小恢复库在干净目录重链输出
`SMALL_RECOVERY result=42`。

**两类故障样例（同一限额服务进程，故障后小库仍可下载）**：

```
POST lib/lib_large_tail_truncated.a -> 422 archive_truncated
  location.offset = 5082（最后一条 60 字节记录头起始；文件在 +30=5112 处截断，
  needed_bytes=60, available_bytes=30, record_stage=header），无归档体/哈希头
POST lib/lib_large_missing_last.a -> 422 required_object_missing
  location.path = /workspace/samples/large-build/missing/calib_block_39.o
  location.archive_offset = 5084, required_symbols=["calib_data_39","calib_len_39"]
POST lib/lib_small_recover.a -> 200（1 成员，SHA 一致）-> 干净目录重链
  SMALL_RECOVERY result=42
再次 POST 小库 -> 200
```

请求序列前后对整个 `samples/large-build` 做 134 个文件的 `(size, sha256)` 快照，
**前后完全一致**（输入文件在请求期间保持不变）。curl 示例实跑记录见
`samples/work/api_examples_transcript.log`（含小旗舰库 SHA 三处一致、两类错误 JSON、
`FW_DEMO result=3111`、`SAMENAME result=1000 2000`）。

## 8. 未完成 / 限制（如实说明）

- **本沙箱没有 Docker / Podman / containerd 二进制，也没有 `/var/run/docker.sock`**，
  因此未能在当前环境实际执行 `docker compose build/up` 与 `verify_compose.sh`、
  `large-bench` profile。已做的替代验证：`docker-compose.yml` 通过 YAML 解析与内嵌
  shell 语法检查；Dockerfile 基线（debian:bookworm-slim + gcc/binutils/Python 3.11）
  与本机实测环境一致；`requirements.txt` 固定闭包已装入 `/tmp/pydeps` 承载全部实跑；
  大库基准的 spawn 模式用的正是任务指定的 `RLIMIT_AS`/`ulimit -v` 限额机制与同一份
  `service/app` 代码。在带 Docker 的评定环境执行
  `bash scripts/verify_compose.sh` 与
  `docker compose --profile large-bench run --rm large-bench` 即可取得容器内一手结果；
  若有差异需按日志再修。
- 计时数字来自本共享沙箱的若干次实跑（HTTP 全程约 3.6–8.3 s，随主机负载波动；
  稳定不变的是 160.05 MiB 产出、SHA、约 160 MiB 磁盘峰值与 tuned 后约 60 MiB
  VmPeak），不是基准测试平均值；结构化原始数据在
  `samples/work-large/bench_report.json` 与 `evidence/`。
- 未做**交叉编译固件**（ARM/RISC-V）对象的真实链接样例：ELF/符号解析架构无关，
  但样例与重链使用 x86_64 gcc；交叉场景需在镜像内加装对应 cross toolchain 与
  sysroot，并用 `verify_e2e.py --cc <cross-gcc>` / 大基准的 `--cc` 验证。
- 接口面向可信 CI/内网，**未加鉴权、限流与多租户隔离**；路径被单一 `BUILD_ROOT`
  约束，compose 中 API 的样例挂载为只读。
- 写入器只生成 GNU 32 位符号表（成员头偏移需 `< 2^32`）；超大归档会得到明确的
  `archive_format_error` 而非静默错误（解析侧已能读 `/SYM64/`）。160 MiB 规模远低于
  该上限。
- 闭包针对“一个入口对象 + 一个薄库”的经典静态归档语义；若原链接还包含接口之外的
  归档、链接脚本、`--start-group/--end-group`、whole-archive 或特殊链接选项，不在
  本次契约范围内（小样本已用真实 `ld --trace` 对拍保证图一致，大样本用运行校验和
  与重链输出对拍保证字节/行为一致）。
- `samples/build/`、`samples/large-build/`、`samples/work/`、`samples/work-large/`
  均为生成物（已写入 `.gitignore`）；工作区保留了本次实跑报告与日志供检查，任何人
  都可用 `samples/make_samples.sh` 与 `samples/tools/make_large_fixture.py` 重建。

## 9. 一键复现清单

```bash
# 方式 A：本机小样本全套（已验证 77/77）
bash scripts/verify_host.sh
PYTHONPATH=service python3 -m unittest discover -s service/tests -v   # 10 tests OK

# 方式 B：160MiB / 128MiB 限额大库全套证据（已验证 24/24）
bash scripts/run_large_bench.sh
cat samples/work-large/bench_report.json | python3 -m json.tool | less

# 方式 C：Docker Compose（在有 Docker 的环境）
docker compose up --build -d api
bash samples/api_examples.sh
bash scripts/verify_compose.sh
docker compose --profile large-bench run --rm large-bench

# 方式 D：手工单请求（小样本）
bash samples/make_samples.sh
MALLOC_ARENA_MAX=1 BUILD_ROOT=$PWD/samples/build PYTHONPATH=$PWD/service \
  python3 -m uvicorn app.main:app --port 8000 &
curl -sS -X POST http://127.0.0.1:8000/api/v1/package \
  -H 'Content-Type: application/json' \
  -d '{"entry":"main.o","thin_archive":"lib/libfw_thin.a"}' \
  -D /tmp/headers.txt -o /tmp/packed.a
grep -i x-pack /tmp/headers.txt
gcc samples/build/main.o /tmp/packed.a -o /tmp/fw && /tmp/fw   # 期望 FW_DEMO result=3111
```
