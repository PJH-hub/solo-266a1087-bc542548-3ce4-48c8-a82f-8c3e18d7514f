# 样例目录

本目录包含 FW 薄库打包服务的全部可复跑样例。完整说明见仓库根目录
[`README.md`](../README.md) 第 6、7 节。

- `src/`：样例 C 源码。
  - `main.c` / `fw_indirect.c` / `chain_{top,mid,leaf}.c`：旗舰综合图
    （三级间接链 + 两个同名 `util.o` + 一个未用成员），期望输出
    `FW_DEMO result=3111`。
  - `main_indirect.c`：纯间接引用场景，期望 `INDIRECT result=111`。
  - `main_samename.c` + `d1_util.c` / `d2_util.c`：不同目录下同名对象
    `obj/d1/util.o`、`obj/d2/util.o`，期望 `SAMENAME result=1000 2000`。
  - `main_missing.c` / `missing_ghost.c`：缺失对象负例（建库后删除
    `obj/ghost/ghost.o`，薄库索引仍保留 `ghost_fn`）。
  - `unused.c`：任何链接都不取用的成员。
- `tools/make_negative_fixtures.py`：字节级构造 `bad_magic.a`、
  `truncated_thin.a`、`libbadobj_thin.a` 与非 ELF 的 `obj/bad/bad.o`。
- `tools/make_large_fixture.py`：用 GNU gcc/as/ar 生成约 160 MiB 的“标定对象”
  大薄库（40 个 4 MiB 块对象，`.incbin` 内嵌确定性载荷，经 hub 闭包全部取用），
  以及尾部记录截断库、最后一个必用对象缺失库和小型恢复库，并完成原始链接、
  捕获校验和期望输出与 `work-large/fixture.json`。
- `tools/run_large_bench.py`：大库限额验证驱动——可自行以 `RLIMIT_AS=128MiB`
  启动固定后的 API（默认 `MALLOC_ARENA_MAX=1`），跑下载/哈希/清单/顺序校验、
  干净目录重链、两类故障与恢复，采样临时磁盘峰值与服务 VmRSS/VmSize，写
  `work-large/bench_report.json`（25 项检查；`--base-url` 可对接 Compose 服务）。
- `api_examples.sh`：对运行中的服务逐条给出可复制的 curl 示例（健康检查、
  打包、analyze、重链、两类 JSON 错误、错误后小库恢复、可选 160 MiB 大库计时）。
- `make_samples.sh`：一键重建 `build/`（编译、`ar rcT` 建薄库、原始链接、
  捕获 `expected/*.out` 与 `fw_trace.txt`）。
- `verify_e2e.py`：对运行中的 FastAPI 服务做 77 项端到端检查
  （含移动 `build/` 目录后的重链比对、36 个截断切点、全部错误码与恢复请求）。
- `expected/`：原始链接的标准输出（生成物，已在工作区保留）。
- `build/`、`work/`、`large-build/`、`work-large/`：生成的构建树与验证产物
  （`.gitignore` 忽略，可随时重建）。

快速复跑（本机）：

```bash
bash ../scripts/verify_host.sh                 # 77 项小样本端到端（自动启停 uvicorn）
bash ../scripts/run_large_bench.sh             # 160 MiB / 128 MiB 限额大库全套证据
WITH_LARGE=0 API_BASE=http://127.0.0.1:8000 bash api_examples.sh
```

容器内复跑（需要 Docker）：

```bash
cd .. && bash scripts/verify_compose.sh                       # 小样本 77 项（api 默认带 128MiB AS 上限）
docker compose --profile large-bench run --rm large-bench     # 容器内大库限额 bench
```
