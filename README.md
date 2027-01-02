# THVV — TokenHub Vendor Verifier

对大模型供应商做**性能压测**与**效果评测**的一体化验证工具集。性能压测支持 OpenAI / Anthropic 双协议端点，效果评测支持任意 OpenAI 兼容端点，跑完自动产出报告与结构化产物。

> 命名：THVV = TokenHub Vendor Verifier，用于供应商引入前的能力验证与产物归档。

---

## 能力总览

| 模块 | 说明 | 状态 |
|------|------|:---:|
| `perf` | 性能压测：1k~200k 输入长度档位 × 并发梯度全组合，含成功率早停、温度 / tokenizer 自适应，产出 **HTML（37 列全指标 + 失败请求明细）+ xlsx 双报告** | ✅ |
| `eval` | 效果评测：18 个主流数据集（ArXiv-Math、AIME25、GPQA-Diamond、HLE、tau2-bench、MMLU-Pro、SimpleQA、LongBench v2、LiveCodeBench、SWE-Bench，及 MSR-VTT、MVBench、TVBench、MathVision、HallusionBench、Video-MME-v2 六个多模态数据集；~~AIME2026~~ 已废弃，数学类改用 ArXiv-Math），自动产出**效果评测报告** | ✅ |

---

## 目录结构

```
├── README.md / README_EN.md   # 本说明（中文 / 英文）
├── .gitignore                 # 产物、数据集缓存、密钥不入库（数据集走 Git LFS）
└── thvv/                      # 所有入口均在 thvv/ 下（先 cd thvv 再操作）
    ├── quickstart.sh          # 一键入口（check / install / perf / eval）
    ├── cli.py                 # 统一 CLI：python3 thvv/cli.py perf|eval|check|install ...
    ├── configs/
    │   ├── env.example        # 配置模板（复制为 .env 使用）
    │   ├── env.demo           # .env 演示样例（OpenAI + Anthropic 双协议）
    │   ├── README.md          # 配置项说明
    │   └── .env               # 实际凭据（不入库）
    ├── perf/                  # 性能压测
    │   ├── run.sh             # 子命令：check / bench / bench-all / report
    │   ├── requirements.txt   # perf 依赖（evalscope[perf]>=0.13.0）
    │   ├── scripts/           # gen_perf_dashboard.py（HTML 唯一出口）/ gen_report_from_db.py（xlsx）/
    │   │                      # export_failure_details.py（失败 CSV）/ setup_tokenizer.py / sla_eval.py（SLA 判定）
    │   ├── datasets/          # 10 个数据集（1k~200k 共 7 主档 + 3 个前缀缓存场景）
    │   ├── references/        # 性能测试报告模板.xlsx
    │   └── results/           # 产物：性能测试报告.html + 性能测试报告.xlsx
    └── eval/                  # 效果评测
        ├── run.sh             # 子命令：check / bench / list
        ├── requirements.txt   # eval 依赖（evalscope 固定 1.9.0）
        ├── scripts/run_eval.py       # 评测引擎（预检查 + 限流重试 + 打包）
        ├── scripts/eval_report_v2.py # 报告生成器
        ├── 效果验收标准.xlsx  # 效果验收标准（eval）
        └── results/           # 产物：<数据集>.html / eval_summary.json / per_sample_details.csv
```

---

## 快速开始

### 1. 配置

```bash
cd thvv
cp configs/env.example configs/.env   # 填写 API_URL / API_KEY / MODEL_NAME / PROTOCOL / TOKENIZER
```

- `API_URL` 必须是**完整请求路径**（OpenAI: `.../v1/chat/completions`；Anthropic: `.../v1/messages`）
- `PROTOCOL` = `openai` | `anthropic`（perf 支持双协议；eval 走 OpenAI 兼容接口，一般无需设置）
- 配置优先级：CLI 参数 > 环境变量 > `configs/.env`

> 除 quickstart.sh 外，也可用统一 CLI：`python3 thvv/cli.py perf bench 1k 20 1`（等价透传，启动时自动加载 `configs/.env`）

### 2. 环境检查 / 安装依赖

```bash
bash quickstart.sh check
bash quickstart.sh install
```

### 3. 性能压测

```bash
bash quickstart.sh perf bench 1k 20 200      # 单档：<bucket> [请求数] [并发]
bash quickstart.sh perf bench-all            # 全档位 × 并发梯度（可配 BUCKETS / CONCURRENCY_LADDER 等）
bash quickstart.sh perf report               # 从 results/ 重新生成报告
```

常用环境变量：`BUCKETS`、`CONCURRENCY_LADDER`、`BUCKET_COOLDOWN`、`N_<label>`（单档请求数）、`SUCCESS_RATE_MIN`（成功率早停）、`ADMISSION_RATIO`（分桶准入比例，默认 0.6，可写 `60` / `60%`）、`ADMISSION_MODEL`（准入判定用的标准模型名，缺省回退 `TARGET_MODEL` / `MODEL_NAME`）、`TEMPERATURE`（默认按模型名自适应：kimi/moonshot=1.0，其余=0.0）、`CLIENT`（xlsx 报告署名）。`MODEL_NAME` 命中常见模型族时 tokenizer 自动识别，`TOKENIZER` 显式设置优先。详见 `thvv/perf/README.md`。

### 4. 效果评测

```bash
bash quickstart.sh eval list                 # 列出 18 个数据集
bash quickstart.sh eval bench arxivmath      # 单数据集（数学类主用；~~aime26~~ 已废弃）
bash quickstart.sh eval bench arxivmath --limit 30 --repeats 1 --eval_batch_size 10
bash quickstart.sh eval bench all            # 全部（默认不含 aime25 / ~~aime26~~ / swe_bench_pro，需显式指定）
```

需 LLM Judge 的数据集（hle / simple_qa，`all` 同样强制）需提供 `--judge_api_key`；judge 模型与地址有默认值（`deepseek-v4-pro` @ `https://api.deepseek.com/v1`），可用 `--judge_model / --judge_base_url` 覆盖。限流自动等待 60s 并注入 `--use-cache` 续跑。详见 `thvv/eval/README.md`。

---

## 报告产物

### 效果评测：`<数据集>.html`（每数据集一份，对外交付物）

报告结构如下，数据全部来自 evalscope 落盘产物（reviews / reports/*.json / task_config.yaml / 日志）：

1. **核心结论** — 正确率 / 题目数 / 异常跳过 KPI
2. **效果与稳定性** — 多轮（repeats）得分对比
3. **用户体验与性能** — TTFT / TPOT / 吞吐分位数
4. **模型与评测配置** — 实际生效参数（凭证脱敏）
5. **逐题结果与评测证据** — 每题完整思维链 / 答案 / 评分
6. **异常跳过题目** — 被 `ignore_errors` 静默丢弃的题及原因分类

典型结果目录：

```
thvv/eval/results/<provider>-<model>-<timestamp>/
├── all_eval_summary.json        # 总汇总（仅 run 根一份）
├── eval_results.tar.gz          # 打包归档（含全部原始产物）
└── arxivmath/
    ├── arxivmath.html           # 效果评测报告（文件名随数据集变化）
    ├── eval_summary.json        # 分数摘要
    ├── per_sample_details.csv   # 逐题明细
    ├── configs/task_config.yaml # 实际生效配置
    └── logs/                    # 运行日志（跳过样本兜底来源）
```

> 原始 `predictions/`、`reviews/`、`reports/`（evalscope 原生产物，占体积 90%+）的信息已提炼进
> 逐题明细与报告，打包归档后自动从散目录清理；失败的数据集保留原始产物便于排障。

### 性能压测：`性能测试报告.html`（阅读版）+ `性能测试报告.xlsx`（指标版）

**HTML**（单文件离线可开，四章结构，指标与 xlsx 完全同口径）：

1. **总体结论** — 总请求 / 成功 / 失败 / 总成功率 + 处置建议
2. **并发梯度对比** — 37 列全指标矩阵：TTFT（Avg/Min/Max/P50/P90/P95/P99）、
   TTLT / Rate / ITL（Avg/P50/P90/P95/P99）、Tokens、Avg Total Time(ms)、
   Output TPM / Output TPS / Input TPM / TPM
3. **失败分析** — 失败原因聚合（429 限流自动识别）+ 占比 + 处置建议
4. **失败请求明细** — 逐条罗列所有失败请求（HTTP 状态码 / 请求 Body / 响应 Body / TTFT / TTLT）

**xlsx**：38 列「性能指标」sheet（口径与 HTML 一致）；失败明细只放 HTML，不在 xlsx 重复。

---

## 效果验收标准

效果验收基线见 [`效果验收标准.xlsx`](./thvv/eval/效果验收标准.xlsx)，各模型精度可在 **±2-4%** 上下浮动：

| 数据集 | kimi-k3 | kimi-k3.1-pro | glm-5.3-flash | glm-5.3-flashx | glm-5.3 | glm-5.4 | deepseek-v4.1-flash-1017 | deepseek-v4.1-flash-1214 | minimax-m4 |
|------|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|
| ArXiv-Math | 39.22 | 48.04 | 17.65 | 29.41 | 17.65 | 52.94 | 49.02 | 50.00 | 35.29 |
| HLE | 44.33 | 50.15 | 34.03 | 31.76 | 37.89 | 43.23 | 43.85 | 43.59 | 44.63 |
| MMLU_Pro | 89.06 | 90.52 | 87.03 | 87.36 | 87.96 | 88.21 | 88.39 | 88.43 | 87.65 |
| Simple_QA | 44.64 | 60.56 | 32.18 | 34.67 | 37.45 | 35.51 | 40.50 | 40.55 | 33.22 |
| GPQA-Diamond | 91.75 | 93.27 | 89.90 | 90.24 | 92.59 | 90.91 | 92.42 | 92.42 | 90.91 |
| LongBench V2 (Short) | 71.67 | 73.89 | 68.33 | 72.78 | 68.33 | 70.56 | 72.22 | 69.44 | 73.89 |
| τ²-Bench · 智慧零售 retail | 81.72 | 82.63 | 89.65 | 86.47 | 90.18 | 87.02 | 86.32 | 86.67 | 86.29 |
| τ²-Bench · 电力技术支持 telecom | 71.95 | 88.40 | 94.78 | 94.79 | 96.26 | 94.02 | 88.27 | 89.51 | 92.46 |
| τ²-Bench · 航空客服 airline | 63.60 | 68.80 | 68.00 | 69.20 | 67.60 | 71.20 | 68.80 | 70.40 | 65.60 |
| τ²-Bench · OVERALL | 74.55 | 82.32 | 87.58 | 86.34 | 88.25 | 86.86 | 83.86 | 84.79 | 84.73 |
| LIVE-CODE-BENCH | 92.51 | 94.12 | 89.00 | 89.95 | 90.43 | 92.80 | 92.23 | 93.65 | 89.86 |
| SWE-bench_Verified_Mini_Agentic | 91.67 | 82.50 | 82.61 | 86.96 | 93.33 | 86.67 | 88.37 | 93.75 | 93.75 |

> "-" 表示该模型未提供该数据集结果；详细数据见 `thvv/eval/效果验收标准.xlsx`。
> 智谱三个模型为 2026-11-19 基线（构建 498 / 499 / 500），取报告「有效题通过率」原文。
> glm-5.4 为 2027-01-03 原厂基线（流水线 12077650 构建 257479392，接入点 `open.bigmodel.cn`，模型名 `glm-5.4`），同样取「有效题通过率」原文；LongBench 取 short，τ² OVERALL 取整卷有效题通过率。
> deepseek-v4.1-flash-1017 为 2027-01-03 原厂基线（流水线 12077650 构建 257479392，接入点 `api.deepseek.com`，模型名 `deepseek-flash`），同样取「有效题通过率」原文；LongBench 取 short，τ² OVERALL 取整卷有效题通过率。
> deepseek-v4.1-flash-1214 为 2026-12-20 原厂基线（流水线 12077650 构建 255002464，接入点 `api.deepseek.com`，模型名 `deepseek-flash`），同样取「有效题通过率」原文；LongBench 取 short，τ² OVERALL 取整卷有效题通过率。
> kimi-k3.1-pro 为 2026-12-27 原厂基线（流水线 12077650 构建 256299429，接入点 `api.moonshot.cn`，模型名 `kimi-k3.1-pro`），同样取「有效题通过率」原文；LongBench 取 short，τ² OVERALL 取整卷有效题通过率。
> glm-5.3-flash 为 2027-01-03 原厂基线（流水线 12077650 构建 257479392，接入点 `open.bigmodel.cn`，模型名 `glm-5.3-flash`），同样取「有效题通过率」原文；LongBench 取 short，τ² OVERALL 取整卷有效题通过率。
> glm-5.3 为 2027-01-03 原厂基线（流水线 12077650 构建 257479392，接入点 `open.bigmodel.cn`，模型名 `glm-5.3`），同样取「有效题通过率」原文；LongBench 取 short，τ² OVERALL 取整卷有效题通过率。
> kimi-k3 为 2026-12-27 原厂基线（流水线 12077650 构建 256299429，接入点 `api.moonshot.cn`，模型名 `kimi-k3`），同样取「有效题通过率」原文；LongBench 取 short，τ² OVERALL 取整卷有效题通过率。
> glm-5.3-flashx 为 2027-01-03 原厂基线（流水线 12077650 构建 257479392，接入点 `open.bigmodel.cn`，模型名 `glm-5.3-flashx`），同样取「有效题通过率」原文；LongBench 取 short，τ² OVERALL 取整卷有效题通过率。
> minimax-m4 为 2027-01-03 原厂基线（流水线 12077650 构建 257479392，接入点 `api.minimaxi.com`，模型名 `MiniMax-M4`），同样取「有效题通过率」原文；LongBench 取 short，τ² OVERALL 取整卷有效题通过率。

---

## 凭据安全

- API Key 只放在 `configs/.env` 或环境变量，**不要写进命令行与代码**
- `.env` 与 `results/`、`datasets/` 缓存均已由 `.gitignore` 排除，不会进版本库
- 报告生成时对配置中的凭证字段自动脱敏

## 版本说明

- eval 侧 evalscope 固定 `1.9.0`（2026-07-20 已验证组合，勿随意升级）；perf 侧 `evalscope[perf]>=0.13.0`
