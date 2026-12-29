# 大模型性能压测工具包

本工具包用于对大模型推理 API 进行标准的性能基准测试（吞吐、延迟、并发能力），基于
[EvalScope](https://github.com/modelscope/evalscope) 性能测试引擎。

**适用任意兼容 OpenAI Chat Completions 或 Anthropic Messages 协议的模型**。工具本身不绑定任何特定模型族或 API 端点——只需在项目级 `thvv/configs/.env` 中填写你的地址、密钥和模型名即可。

> 配置文件中的 GLM-5.2 和 GLM-4.6 tokenizer **仅为示例**，使用前请替换为你的实际模型和对应的 tokenizer。

---

## 目录结构

```
├── run.sh                        # 一键入口（check / bench / bench-all / report）
├── requirements.txt              # Python 依赖（evalscope[perf]>=0.13.0）
├── datasets_clean/               # 压测数据集（脱敏语料构建，带前缀缓存命中）
│   ├── perf_zh_1k.jsonl          # ~1k  token，命中率 33.3%
│   ├── perf_zh_9k.jsonl          # ~9k  token，命中率 67.2%
│   ├── perf_zh_16k.jsonl         # ~16k token，命中率 67.2%
│   ├── perf_zh_32k.jsonl         # ~32k token，命中率 89.5%
│   ├── perf_zh_64k.jsonl         # ~64k token，命中率 89.5%
│   ├── perf_zh_128k.jsonl        # ~128k token，命中率 89.5%
│   ├── perf_zh_200k.jsonl        # ~200k token，命中率 96.0%
│   ├── perf_zh_512k.jsonl        # ~512k token，命中率 96.8%
│   └── perf_zh_1m.jsonl          # ~1m token（旧冷启动数据，默认不跑）
├── references/                   # 性能测试报告模板.xlsx
├── scripts/
│   ├── setup_tokenizer.py        # 下载/校验 tokenizer（bench / bench-all / check 启动前自动调用）
│   ├── gen_perf_dashboard.py     # HTML 报告唯一出口：性能测试报告.html
│   ├── gen_report_from_db.py     # 38 列 Excel 指标报告：性能测试报告.xlsx
│   ├── export_failure_details.py # （手动工具）失败请求 CSV 导出
│   ├── sla_eval.py               # （手动工具）SLA 验收评估：TTFT P50/P90 分档阈值 + 吞吐下限判定
│   ├── sanitize_dataset.py       # 敏感内容扫描/脱敏/整段替换（report / mask / replace / drop）
│   ├── audit_dataset.py          # 数据集独立复核（L1 原样 / L2 去空白 / L3 去标点 + 质量检查）
│   ├── fetch_wiki_pool.py        # 从中文维基抽取干净文本块，构建超长档位语料池
│   └── build_long_bucket.py      # 生成 512k / 1m 超长档位数据集（按 tokenizer 实测 token 拼接）
└── results/                      # 压测产物（自动创建，已由 .gitignore 排除）
```

> 运行配置统一放在项目级 `thvv/configs/`（模板 `thvv/configs/env.example`，复制为 `.env` 使用），不在本目录。

---

## 快速开始

### 1. 安装依赖

```bash
pip install -r requirements.txt
```

### 2. 配置

```bash
cp ../configs/env.example ../configs/.env   # 即项目级 thvv/configs/
```

编辑 `configs/.env`，填写必填项：

```bash
# ===== OpenAI 协议示例 =====
PROTOCOL=openai
API_URL=https://你的服务地址/v1/chat/completions
API_KEY=你的密钥
MODEL_NAME=你的模型名
TOKENIZER=你的tokenizer仓库名

# ===== Anthropic 协议示例（Claude 系列）=====
# PROTOCOL=anthropic
# API_URL=https://api.anthropic.com/v1/messages
# API_KEY=sk-ant-xxx
# MODEL_NAME=claude-3-5-sonnet-20241022
# TOKENIZER=Xenova/gpt-4o
```

| 模型族 | TOKENIZER 示例（ModelScope 仓库名） |
|---|---|
| GLM-4 / GLM-5 | `ZhipuAI/GLM-4.6` |
| DeepSeek V3 / V4 | `deepseek-ai/DeepSeek-V3` |
| MiniMax M2 / M2.7 / M4 | `MiniMax/MiniMax-M2` |
| Kimi K2.5 / K2.6 / K2.7 | `moonshotai/Kimi-K2-Thinking` |
| Hunyuan / HY4 | `Tencent-Hunyuan/Hunyuan-A13B-Instruct` |
| Claude / GPT 系列 | `Xenova/gpt-4o`（近似） |

> `TOKENIZER` 可留空：`MODEL_NAME` 命中常见模型族（GLM / DeepSeek / MiniMax / Kimi / Qwen / Hunyuan / Llama / Mistral / Baichuan / Yi / Gemma / Claude / GPT / Phi）时自动推断，显式设置优先。evalscope 通过 ModelScope 加载分词器，手动指定时需填写 ModelScope 仓库名（如 `ZhipuAI/GLM-4.6`、`MiniMax/MiniMax-M2`、`LLM-Research/Meta-Llama-3.1-8B-Instruct`、`01ai/Yi-1.5-34B-Chat`；仅存在于 HuggingFace 的名字压测时会 404）。
> 超长档位 512k/1m 的 token 计数/过滤固定用数据集构建时的 GLM-4.6 分词器（`DATASET_TOKENIZER`，默认 `ZhipuAI/GLM-4.6`），**不受 `TOKENIZER` 影响**：换成被测模型的分词器后计数会少几个百分点，样本整体落到区间下限以下，报 `produced no conversations`。离线环境把 `DATASET_TOKENIZER` 指向本地 GLM-4.6 分词器目录。
> 采样温度无需手动设置：默认按模型自适应（kimi/moonshot 系列 = 1.0，其余 = 0.0），可用环境变量 `TEMPERATURE` 显式覆盖（优先级最高）。

### 3. 环境检查

```bash
bash run.sh check
```

### 4. 小跑验证

```bash
bash run.sh bench 1k 20 1
```

参数含义：`bucket=1k, 请求数=20, 并发=1`

### 5. 正式压测

```bash
# 16k 输入，250 请求，32 并发
bash run.sh bench 16k 250 32

# 64k 输入，400 请求，64 并发
bash run.sh bench 64k 400 64

# 128k 输入，500 请求，128 并发
bash run.sh bench 128k 500 128
```

支持的所有档位：

```text
1k  9k  16k  32k  64k  128k  200k  512k  1m
```

> `bench-all` 默认跑 8 个档位（**暂不含 1m**，数据集 `perf_zh_1m.jsonl` 保留，
> 需要时用 `BUCKETS="... 1m"` 或 `bash run.sh bench 1m` 单独跑）。
> 并发梯度按**档位能力上限**裁剪（`bucket_max_parallel`），
> 超长档位不再沿用 128 并发；200k 额外补一个 16 并发点（`bucket_extra_parallels`）：

| 档位 | 单条 token | 实际并发梯度 | 默认请求数 | 说明 |
|---|---|---|---|---|
| 1k ~ 32k | 1,228 ~ 36,000 | 1 8 32 64 128 | 20/60/120/200/400 | 不变 |
| 64k | 72,000 | 1 8 32 64 | 20/60/120/200 | 128 并发删掉 |
| 128k | 144,000 | 1 8 32 | 20/60/120 | 64/128 并发删掉 |
| 200k | 220,000 | 1 8 **16** | 20/60/80 | 32/64/128 删掉，补 16 观察中段拐点 |
| 512k | 540,000 | 1 8 | 20/60 | 32/64/128 并发删掉 |
| 1m | 1,030,000 | 1 8 | 20/60 | 32/64/128 并发删掉；**默认 bench-all 不跑** |

> ⚠️ 高并发点的 TPM 会超过 1000 万（实测：32k×128 约 1117 万、64k×64 约 1251 万、
> 128k×32 约 1317 万、200k×16 约 1050~1350 万）。若被测网关有硬性 TPM 配额，
> 这些点会返回 429——这是「打满配额」的有效观测，不是配置错误。
> `TPM_BUDGET` 只按「单条 token × 并发」折算，假设每条请求耗时 60 秒，
> 实测更快时真实 TPM 会是它的数倍，**不能当硬限流用**；要严格限速请用 evalscope 的 `--rate`。

```bash
BUCKETS="1k 9k 16k 32k 64k 128k 200k 512k 1m" bash run.sh bench-all   # 显式把 1m 加回默认全档
bash run.sh bench 1m 5 1                            # 1m 档单独跑 5 条请求 / 并发 1
CONCURRENCY_LADDER="1 8" bash run.sh bench-all      # 自定义梯度，仍受档位上限裁剪
TPM_BUDGET=10000000 bash run.sh bench-all           # 额外叠加 TPM 预算（默认 0=不启用），与上限取较小者
```

> 1m 档能否跑通还取决于被测模型上下文：TokenHub 网关 minimax-m3.1-flash（TPM 100 万）直接 429，
> DeepSeek 原厂（实测 88 万 token 可入）正常。

> 启动后进程在后台运行，会打印 PID 和日志路径。
> 使用 `tail -f results/perf-*-*/run.log` 跟踪进度。

#### 预热（`WARMUP_NUM`，默认 8；超长档按 token 预算回落）

每个档位 / 并发阶梯正式测量前，先发 `WARMUP_NUM` 条请求把服务端 prefix cache 建好，
这 N 条**不进任何统计**（evalscope `--warmup-num`：日志里是独立的 `Warmup[...]` 进度条，
不落 `benchmark_data.db`，报告与缓存命中率都不含它们）。

为什么需要：每档数据集按「4 组公共前缀轮转」排列（见 `datasets_clean/META.json` 的
`design` 字段），前 4 条正好各是一次前缀组首访，全是冷请求。不预热时这 4 条直接摊进
平均值，且输入越长摊得越狠——实测 512k / 并发 1（20 条请求）outTPS 130.6，剔除这 4 条
后 140.7，与并发 8 的单流 140.5 对齐；1k~200k 档影响 ≤2%。

为什么默认 8（= 4 组 × 2 轮）：只预热一轮时，4 条请求自己是「缓存写入者」，未必吃到命中；
实测 tokenhub 上 `glm-5.3` 前两次请求 `cached_tokens=0`、第 3 次才命中，说明缓存生效有滞后，
一轮预热后首条正式请求仍可能落在未生效窗口里。第二轮在「本该命中」的状态下复核，
把这个窗口也覆盖掉。

超长档的代价是真实的，所以有 `WARMUP_TOKEN_BUDGET`（默认 2000000 tokens）按档位裁剪：

| 档位 | 8 条预热 ≈ 预填 token | 实际条数 | 实付预填 |
|---|---|---|---|
| 1k~200k | 8k ~ 1.6M | 8（跑满） | 8k ~ 1.6M |
| 512k | 4.2M | 4（回落，4 组各一次） | ≈ 2.1M |
| 1m | 8.4M | 4（同上，1m 默认不跑） | ≈ 4.2M |

##### 预热只 prefill，不生成答案（`WARMUP_MAX_TOKENS`，默认 1）

evalscope 的 warmup 只是把请求标记为「不计入统计」，请求体仍沿用正式参数，所以每条预热会
**完整生成一遍答案**。实测 `--max-tokens 4096` 下模型输出 1500~2800 tokens、单条 11~16s，
而 TTFT 只有 0.15~1.1s —— 8 条串行白烧 1.5~2 分钟/测量点，`bench-all` 的每个 p=1 阶梯都要烧一次。

预热的目的只是让服务端把前缀的 KV 缓存建好，不需要输出内容，所以在预热 phase 内把
`max_tokens` 临时压到 1（`scripts/warmup_short.py`，phase 结束 `finally` 恢复，正式测量不受影响）：

| 预热参数 | 单条耗时（1k 档实测） | 2 条预热 | 8 条串行 |
|---|---|---|---|
| 沿用 4096 | 11~16s | ~30s | 1.5~2.2 min |
| `max_tokens=1`（默认） | **0.55~0.70s** | **1.2s** | 5~6s |

真机验证（deepseek-flash / 1k / p=1 / `--warmup-num 2`）：两条预热都是 `max_tokens=1`、
0.70s 与 0.55s，紧随其后的正式请求仍是 `max_tokens=4096`、9.71s，统计里只有正式那条。

```bash
bash run.sh bench 128k 500 32                              # 默认：8 条，预热 max_tokens=1
WARMUP_TOKEN_BUDGET=0 bash run.sh bench 512k 60 8          # 关掉裁剪，512k 也跑 8 条
WARMUP_NUM=16 bash run.sh bench 32k 500 32                 # 手动加量
WARMUP_MAX_TOKENS=0 bash run.sh bench 9k 100 8             # 预热沿用正式参数（旧行为）
WARMUP_NUM=0 bash run.sh bench 512k 20 1                   # 关掉预热，专门量冷启动成本
```

> 副作用：预热请求的输出从 2000+ tokens 变成 1 token，`completion_tokens` 相关的供应商计费
> 也同步减少（预热本来就不该产生业务输出）。若某供应商要求 `max_tokens` 必须 ≥ 某值，
> 用 `WARMUP_MAX_TOKENS` 给个更大的数即可。


> 注意：预热只消除「测试脚本自己的首访偏差」，**不做任何路由干预**（不注入 session 头）。
> 若供应商实例间缓存不共享，预热只能保证每组有 1 条请求把缓存写进它命中的那个实例；
> 这类问题应该作为网关/供应商缺陷单独上报，而不是靠亲和手段美化命中率。

### 6. 报告

`bench` / `bench-all` 跑完会**自动生成**两份报告（HTML 阅读版 + xlsx 指标版），无需手动操作；路径见下方常见问题。

中途中断 / 异常失败后手动补报告：

```bash
# HTML 报告（参数透传 gen_perf_dashboard.py）
bash run.sh report --run-dir results/perf-<bucket>-<ts> --model "模型名"

# Excel 指标报告（--client 用于报告署名，也可用环境变量 CLIENT）
python3 scripts/gen_report_from_db.py --results-dir results --client "供应商名称" \
    --out results/性能测试报告.xlsx
```

---

## 输出指标说明

压测产出两份报告（同目录、同名不同扩展名）：

**`性能测试报告.html`**（阅读版，`gen_perf_dashboard.py` 生成，单文件离线可开）：

```
一、总体结论      总请求数 / 成功 / 失败 / 总成功率 + 处置建议
二、并发梯度对比  按档位分表，指标与 xlsx 性能指标 sheet 完全同口径：
                  总请求 / 成功 / 失败 / 成功率，TTFT（Avg/Min/Max/P50/P90/P95/P99）、
                  TTLT 与 Rate（Avg/P5/P50/P90/P95/P99）与 ITL（Avg/P50/P90/P95/P99）、Tokens 三项、
                  Avg Total Time(ms)、Output TPM / Output TPS / Input TPM / TPM
三、失败分析      失败原因聚合统计（限流 / 超时 / 服务端错误 ...）+ 占比
四、失败请求明细  逐条罗列所有失败请求：HTTP 状态码 / 请求 Body / 响应 Body /
                  TTFT / TTLT（不提取 Request ID，与效果评测口径一致）
```

**`性能测试报告.xlsx`**（指标交付版，`gen_report_from_db.py` 生成）：

```
性能指标 sheet：客户端 / 数据集 / 并发数 / 总请求数 / 成功数 / 失败数 / 成功率
  TTFT：Avg / Min / Max / P50 / P90 / P95 / P99（首 token 时延，秒）
  TTLT：Avg / P50 / P90 / P95 / P99（总时延，秒）
  Rate：Avg / P5 / P50 / P90 / P95 / P99（生成速率，tokens/s）
  ITL：Avg / P50 / P90 / P95 / P99（token 间隔，秒）
  Token：Avg Prompt / Avg Completion / Total Tokens
  吞吐：Output TPM / Output TPS / Input TPM / TPM
  SLA判定 / SLA未达标项：逐行验收结论（见下）
SLA判定标准 sheet：各档位 TTFT P50/P90 阈值 + Avg Rate 下限，便于对照
```

### SLA 不达标标红

两份报告都会按 `性能验收标准.xlsx` 的阈值逐行判定，**不达标直接标红**（阈值单一事实源：`scripts/sla_eval.py`）：

| 判定项 | 口径 |
|------|------|
| 请求成功率 | 必须 100% |
| Avg TTFT | ≤ 档位 P50 阈值（<4K:2s / <8K:2.5s / <32K:4s / <64K:8s / <128K:15s / <256K:30s） |
| P90 TTFT | ≤ 档位 P90 阈值（5s / 5s / 8s / 15s / 35s / 70s） |
| Avg Rate(t/s) | > 30 t/s（OTPS 下限）。P5 Rate 只展示，不参与标红 |

- xlsx：不达标行整行淡红，超标单元格深红加粗，`SLA未达标项` 列给出具体数值与阈值；
- html：不达标行 `row-bad` 淡红，超标单元格 `cell-bad` 深红，每张表上方标出该档位阈值，总体结论多一张「SLA 不达标」卡片并列出明细。

> 档位按该行实测 `Avg Prompt Tokens` 归档；不在 1K~256K 区间（如 512k/1m 超长档）只记录提示、不参与判定。

> **准入比例可配**：命中准入表的模型走上下文分桶准入，TPS（实测/基准）与 TTFT（基准/实测）均需 ≥ `ADMISSION_RATIO`。
> 默认 60%，可用环境变量 `ADMISSION_RATIO=0.6` / `60` / `60%` 覆盖，也可给报告脚本传
> `--admission-ratio 70`。流水线链路：官方流水线 11768664 的 `ADMISSION_RATIO` 入参 →
> 性能子流水线 12000371 → `thvv/perf/run.sh` → 两份报告。
>
> **HTML 报告内可交互调整比例**：命中准入模型的报告顶部带「准入比例」下拉，默认选中生成时
> 传入的比例（60%/90% 为快捷选项；传入其他比例时会作为选项加入并默认选中；另有「自定义」
> 可输入任意百分比），切换后按同一套规则实时重算标红、SLA 不达标卡片/明细和基准提示。
> 该控件仅影响浏览展示，不改动 HTML 内嵌的证据 meta；未命中准入模型时不显示该控件。
>
> **准入基准数据（敏感，不在仓库中）**：分桶基准值（各供应商准入期原厂实测）存放在
> 流水线环境变量 `ADMISSION_BASELINES`（JSON 字符串）中，由前置「准备准入基准数据」
> 阶段校验后注入所有区域任务；本地调试同样用 `ADMISSION_BASELINES` 传 JSON 字符串，
> 或用 `ADMISSION_BASELINES_FILE` 指向 JSON 文件，格式见 `scripts/sla_eval.py` 的
> `_load_admission_tables`。未提供基准数据时准入判定自动关闭（仅判成功率），
> 不影响压测与报告生成。
>
> **准入模型名**：准入表按「规范化后精确匹配」，不做接入点名包含匹配。`ep-xxx`、
> `deepseek-v4.1-flash-1017` 这类带后缀的名字请用 `ADMISSION_MODEL`（流水线取
> `TARGET_MODEL`）指定标准名，例如 `ADMISSION_MODEL=deepseek-v4.1-flash`；报告脚本对应
> 参数为 `--admission-model`，缺省回退 `--model`。

> 失败请求的逐条明细只在 HTML 报告第四章「失败请求明细」中呈现，xlsx 不再包含该 sheet。

---

## 数据集说明

数据集为中文长文档对话，每行一组 OpenAI Messages 格式的 JSON 数组：

```json
[
  {"role": "system", "content": "你是一名财经分析助理..."},
  {"role": "user", "content": "<中文长文档 + 问题>"}
]
```

### 缓存命中版本（当前默认）

`datasets_clean/perf_zh_<bucket>.jsonl` 已替换为由脱敏语料池构建的
「带前缀缓存命中」版本：每条请求共享同一段长前缀（长度 = 目标命中率 × 档位长度），
尾部内容各不相同，服务端 prefix cache 可复用，TTFT 与线上一致。

| 档位 | 条数 | 前缀分组 | 目标命中率 | 公共前缀 |
|---|---|---|---|---|
| 1k   | 200 | 4×50 | 33.3% | ~341 token |
| 9k   | 200 | 4×50 | 67.2% | ~6.2k |
| 16k  | 200 | 4×50 | 67.2% | ~11k |
| 32k  | 200 | 4×50 | 89.5% | ~29.5k |
| 64k  | 200 | 4×50 | 89.5% | ~58.7k |
| 128k | 200 | 4×50 | 89.5% | ~117.7k |
| 200k | 150 | 4×37 | 96.0% | ~196.7k |
| 512k | 100 | 4×25 | 96.8% | ~495.7k |
| 1m   | 100 | —     | 0%（仍是旧冷启动数据，未生成缓存版） | — |

命中率取值为压测目标口径（按档位设定）。
构造方式与重现步骤见 `scripts/build_hot_dataset.py`。

> 冷启动版本不再随仓库保留（占用 3.2GB）；需要 A/B 对比时用
> `scripts/build_hot_dataset.py --dataset-dir <旧语料目录>` 重新生成即可。
>
> 注意：部分网关的响应体不返回 `usage` 明细，此时报告里的 `Cache Hit Rate`
> 会恒为 0（测不到，而非未命中）；判断命中是否生效请对比同档位的 TTFT。

### 重新生成

```bash
# 1) 准备脱敏语料池（内部流程，产物为 JSONL，不入库）
#    每行一条语料，字段：{"system": "...", "texts": ["...", ...]}


# 2) 按档位构造公共前缀 + 唯一尾部（长度沿用原档位区间）
python3 scripts/build_hot_dataset.py \
    --buckets 1k 9k 16k 32k 64k 128k 200k 512k \
    --count 200 200 200 200 200 200 150 100 \
    --pool-jsonl .cache/cls_clean.jsonl --out-dir datasets_hot

# 3) 覆盖默认数据集（旧的直接替换，不保留备份）
rm -rf datasets_clean && mv datasets_hot datasets_clean
```

### 长度区间

### 超长档位（512k / 1m）

两档不来自原有语料，改为从中文维基百科重新构建，避免长文本反复拼接同一批段落：
`generated from wikimedia/wikipedia 20231101.zh` → 按句切块、去重、丢弃敏感块 → 按 tokenizer
实测 token 数累加到目标长度（字符数估算会偏 30%+，现有语料 chars/token 在 1.04~2.0 之间波动）。

```bash
# 1) 抽取干净语料池（400M 字符，约 5 分钟，产物 .cache/ 不入库）
python3 scripts/fetch_wiki_pool.py --pool-chars 400000000
# 2) 生成两档（token 精度 ±0.1%，跨样本块重复率 0%）
python3 scripts/build_long_bucket.py --pool-file .cache/wiki_zh_pool.jsonl \
    --buckets 512k 1m --count 200 100
```

实测：池 318,820 块 / 400M 字符（丢弃敏感块 80,284）；512k 均值 512,505 token，1m 均值 1,000,565 token；
复核 L1/L2 均为 0 命中。语料来源与许可（CC BY-SA 4.0）见 `SOURCE.md`。

> 1M token 远超常见模型上下文（GLM-4.6 为 128k），用于测长上下文承载与截断行为，模型侧拒绝属预期。

### 敏感内容脱敏（重要）

原始语料来自真实中文网页/文档（法规、百科、产品手册、新闻等），夹带涉政/涉台、翻墙、赌博、色情等内容，
压测时会被供应商内容安全策略拦截（如 HTTP 400 `data_inspection_failed`），**把内容审核失败算成压测失败，
虚降成功率并污染结论**。实测命中率随输入长度陡增：

| 档位 | 1k | 9k | 16k | 32k | 64k | 128k | 200k |
|---|---|---|---|---|---|---|---|
| 命中行占比 | 6.8% | 22.9% | 45.0% | 66.1% | 87.4% | 98.0% | 99.6% |
| 替换处数 | 452 | 2,627 | 5,076 | 9,592 | 20,065 | 39,667 | 21,429 |

> 注意：语料是 PDF/网页抓取产物，存在大量「选 举」「中 华 民 国」这种**字间插空格**的排版，
> 直接字符串匹配会大面积漏检。清洗与复核都开词内空白容忍（`--no-space-tolerant` 可关）。

工具：`scripts/sanitize_dataset.py` + 词表 `scripts/sensitive_words.txt`（可自行增删词）。

当前 `datasets_clean/` 由 `replace` 模式生成：命中片段整段替换为**从干净语料池（1k/9k/16k 中未命中的句段）取出的等长自然文本**，
不是打码；行数、字符数、token 长度分布完全不变，读起来仍是正常中文/英文词。

```bash
# 仅统计风险面（不写文件）
python3 scripts/sanitize_dataset.py report --buckets 1k 9k

# 整段替换为干净语料（推荐，当前 datasets_clean/ 即此模式产出）
python3 scripts/sanitize_dataset.py replace --out-dir datasets_clean

# 等长打码（命中词 -> 中性填充文本）
python3 scripts/sanitize_dataset.py mask --out-dir datasets_masked

# 丢弃命中行（长档位命中率过高，一般不推荐）
python3 scripts/sanitize_dataset.py drop --buckets 1k
```

> 词表同时收录简体与繁体变体（语料里有台湾法规等繁体条目），新增词直接追加到 `scripts/sensitive_words.txt` 后重跑 `replace` 即可。

复核用独立脚本（不与清洗逻辑共用实现）：

```bash
python3 scripts/audit_dataset.py --in-dir datasets_clean        # 全量
python3 scripts/audit_dataset.py --in-dir datasets_clean --buckets 128k --limit 100
```

三级口径：L1 原样匹配 / L2 去空白后匹配（查「选 举」这类排版）/ L3 去标点后匹配（查「国、会」这类，跨词拼接误报偏高）。
另附语料质量检查：JSON 坏行、空内容、控制字符、超长同字重复（用于确认替换没有引入新问题）。

当前 `datasets_clean/` 复核结果（12788 行全量）：L1 = 0，L2 = 0，L3 = 435 行（3.4%，均为跨标点拼接，
如「全国、会议」被判成 `国会`，模型审核不会命中）；控制字符与超长重复行数与原始语料完全一致（284 / 993 @128k），
说明替换未引入新的质量问题。

`run.sh` 默认使用 `datasets_clean/`；也可显式指定其他目录：

```bash
DATASET_DIR=datasets bash run.sh bench 128k 500 128   # 用原始语料
DATASET_DIR=datasets_clean bash run.sh bench 128k 500 128
```

> 压测只关心 token 长度与吞吐，脱敏不改变语义也不改变长度分布，对压测指标无影响。

---

## 常见问题

**Q: 首次压测时 tokenizer 会自动下载吗？**

会。`run.sh bench` / `bench-all` / `check` 启动前会自动检测 tokenizer 本地缓存，未缓存时自动调用 `scripts/setup_tokenizer.py` 从 HuggingFace / ModelScope 下载，无需手动执行。海外环境如遇下载慢，可设置 HF 镜像：

```bash
export HF_ENDPOINT=https://huggingface.co
```

**Q: 提示 `configs/.env 不存在`？**

```bash
cp ../configs/env.example ../configs/.env
```

**Q: 压测成功后会自动出报告吗？中途中断呢？**

跑完（正常结束）会自动生成两份报告：
- **单档压测** (`bench`)：`results/perf-<bucket>-<ts>/性能测试报告.html` + `性能测试报告.xlsx`
- **全档位压测** (`bench-all`)：`results/_group_<ts>/性能测试报告.html` + `性能测试报告.xlsx`（跨档位汇总）

报告路径会在结束时打印。若中途 Ctrl+C 中断或异常失败，不会自动出报告，已跑完的 `benchmark_data.db` 不会丢失，手动运行即可补出报告：
```bash
bash run.sh report --run-dir results/perf-<bucket>-<ts> --model "模型名"
# 全档位组目录：
bash run.sh report --run-dir results/_group_<ts> --model "模型名"
```

**Q: 如何只保留部分数据集以减小包体积？**

删除 `datasets_clean/` 下不需要的 `perf_zh_*.jsonl` 即可，脚本会自动跳过缺失的档位。

**Q: 失败请求详情包含哪些信息？**

报告逐条罗列所有失败请求（success=0），每条包含：请求 Body、HTTP 状态码、
响应 Body（db 的 error 列文本，即原始 HTTP 错误体，含错误码/错误消息）、TTFT、TTLT。

不提取 Request ID（与 eval 报告口径一致）：需要追踪单个请求时，以响应 Body
中的原始错误体为准；完整失败清单也可用 `scripts/export_failure_details.py`
导出为 CSV（request + response 全量字段）。
