#!/usr/bin/env bash
# ============================================================
# 大模型性能压测（OpenAI 协议通用）一键启动脚本
# ============================================================
# 用法：
#   bash run.sh check                        # 环境检查
#   bash run.sh bench <bucket> [N] [P]       # 跑单档压测
#   bash run.sh bench-all                    # 全档位 × 并发梯度压测
#   bash run.sh report                       # 从 results/ 生成报告
#
# <bucket> = 1k | 9k | 16k | 32k | 64k | 128k | 200k
# N        = 请求总数，默认 500
# P        = 并发数，默认 10
#
# bench-all 环境变量：
#   BUCKETS             档位列表，默认 "1k 9k 16k 32k 64k 128k 200k 512k"
#                       （1m 档暂停默认压测，数据集保留；需要时用 BUCKETS 显式带上，
#                         或直接 bash run.sh bench 1m）
#   CONCURRENCY_LADDER  并发梯度，默认 "1 8 32 64 128"。显式设置后不再追加档位专用并发。
#                       未设置时 200k 会自动补一个 16 并发点（bucket_extra_parallels）。
#   TPM_BUDGET          TPM 预算（tokens/min），默认 0 = 不限制。按「单条 token × 并发」裁剪并发阶梯，
#                       请求数也不超过该档可用并发数；某档连并发 1 都超预算则整档跳过。
#                       注意：该折算假设每条请求耗时 60 秒，实测更快时真实 TPM 会是数倍，
#                       不能当硬限流；要严格限速请直接用 evalscope 的 --rate。
#   BUCKET_COOLDOWN     档间冷却秒数，默认 120
#   N_<label>           覆盖特定档位的请求数（如 N_1k=20 N_9k=100）
#   SUCCESS_RATE_MIN    成功率早停阈值（百分比，默认 0=关闭）；
#                       某档并发跑完后成功率低于此值时，跳过该 bucket 剩余更高并发，
#                       直接切到下一个 bucket。设为 0 可关闭早停。
#   ADMISSION_RATIO     分桶准入比例（默认 0.6 = 60%）；命中准入表的模型按
#                       TPS/TTFT 相对分桶基准判定，未达该比例即整行标红。
#                       支持 0.6 / 60 / 60%，由 sla_eval.py 统一解析，可被流水线传入覆盖。
#   ADMISSION_MODEL     准入判定用的标准模型名（如 glm-5.3-flash）；缺省依次回退
#                       TARGET_MODEL、MODEL_NAME。准入表只做精确匹配，接入点名
#                       或带版本后缀的名字必须用这个变量指定标准名。
#   WARMUP_NUM          每次测量前的预热条数（默认 8 = 4 组前缀 × 2 轮，不计入统计）。
#                       每档数据集是 4 组公共前缀轮转取样本：第一轮 4 条把 4 组各建一次
#                       缓存，第二轮在「本该命中」的状态下复核，覆盖服务端缓存写入有延迟
#                       的情况（实测 glm-5.3 前两次请求 cached_tokens=0，第 3 次才命中）。
#                       设 0 关闭，需要测冷启动成本时用。
#   WARMUP_TOKEN_BUDGET 预热 token 预算（默认 2000000）。按档位单条 prompt 长度裁剪实际
#                       预热条数，超长档不被 8 条翻倍（512k 档会回落到 4 条 = 4 组各一次），
#                       低档位不受影响仍跑满 WARMUP_NUM。设 0 关闭裁剪。
#   WARMUP_MAX_TOKENS   预热请求的 max_tokens（默认 1）。预热只需要 prefill 把缓存建好，
#                       不需要生成答案：实测 --max-tokens 4096 时每条预热白输出
#                       1500~2800 tokens、单条 11~16s，压到 1 后只剩 TTFT（1~2s）。
#                       由 scripts/warmup_short.py 在预热 phase 内临时替换、结束恢复，
#                       正式测量不受影响。设 0 关闭（预热沿用正式参数）。
#   DATASET_TOKENIZER   超长档位（512k/1m）计数/过滤用的分词器，默认 ZhipuAI/GLM-4.6
#                       （ModelScope 镜像，与数据集构建用的 zai-org/GLM-4.6 分词器字节一致）。
#                       仅影响 512k/1m，其它档位仍按 TOKENIZER/MODEL_NAME。
#                       未设置时若显式设置了 TOKENIZER，则这两档沿用该 TOKENIZER。
#
# 配置：cp configs/env.example configs/.env 后填写（支持任意 OpenAI 兼容端点）
# ============================================================
set -eu

KIT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$KIT_DIR"

# 注入 sitecustomize 兼容补丁：修复 transformers 5.x 下 apply_chat_template 返回
# BatchEncoding 导致的 evalscope token 计数错误（produced no conversations）
export PYTHONPATH="$KIT_DIR/scripts${PYTHONPATH:+:$PYTHONPATH}"

# .env 在项目根目录 configs/ 下（perf 的上一级）
ROOT_DIR="$(cd "$KIT_DIR/.." && pwd)"

# ---- 加载 .env ----
load_env() {
    if [[ -f "$ROOT_DIR/configs/.env" ]]; then
        set -a; source "$ROOT_DIR/configs/.env"; set +a
    elif [[ -f configs/.env ]]; then
        set -a; source configs/.env; set +a
    else
        echo "[warn] configs/.env 不存在，使用环境变量或默认值" >&2
    fi
}

load_env

# 数据集目录：默认优先 datasets_clean/（已脱敏，避免供应商内容安全拦截污染成功率），
# 不存在时回落到 datasets/（原始真实语料，含敏感内容）。
# 可用 DATASET_DIR=<目录> 显式指定。
if [[ -d "datasets_clean" ]]; then
    _DEFAULT_DATASET_DIR="datasets_clean"
else
    _DEFAULT_DATASET_DIR="datasets"
fi
DATASET_DIR="${DATASET_DIR:-$_DEFAULT_DATASET_DIR}"

# 统一变量名：API_URL / API_KEY / MODEL_NAME
API_URL="${API_URL:-${TOKENHUB_URL:-}}"
API_KEY="${API_KEY:-${TOKENHUB_KEY:-}}"
MODEL_NAME="${MODEL_NAME:-${TOKENHUB_MODEL:-}}"

# 协议：openai（OpenAI Chat Completions）或 anthropic（Anthropic Messages，Claude 系列）
# 两者均基于 evalscope perf 引擎，通过 --api 选择对应 plugin
PROTOCOL="${PROTOCOL:-openai}"
if [[ "$PROTOCOL" != "openai" && "$PROTOCOL" != "anthropic" ]]; then
    echo "[fail] PROTOCOL 仅支持 openai 或 anthropic，当前 PROTOCOL=$PROTOCOL" >&2
    exit 1
fi

# 分桶准入比例：TPS/TTFT 相对基准达到该比例才算达标（默认 60%）。
# 可写 0.6 / 60 / 60%，由 scripts/sla_eval.py 统一解析；官方流水线同名变量传入即生效。
export ADMISSION_RATIO="${ADMISSION_RATIO:-0.6}"

# 准入判定用的标准模型名：优先 ADMISSION_MODEL，其次流水线的 TARGET_MODEL，
# 最后回退请求体模型名。准入表只做「规范化后精确匹配」，接入点/版本后缀名必须靠这里指定。
export ADMISSION_MODEL="${ADMISSION_MODEL:-${TARGET_MODEL:-$MODEL_NAME}}"

# ---- 连接配置校验 ----
# 背景：evalscope 对 --url 做过「无端点后缀就自动补」的处理，空串会被补成 '/chat/completions'，
# 随后 aiohttp 直接抛 InvalidUrlClientError: /chat/completions（相对路径，非绝对 URL）。
# 因为脚本带了 --no-test-connection，这个错误不会在启动阶段暴露，而是每个请求失败一次，
# 表现为大量 ERROR 堆栈但成功率 0。这里把校验前置。
validate_conn() {
    local bad=0
    if [[ -z "${API_URL:-}" ]]; then
        echo "[fail] API_URL 为空：evalscope 会把它补成 '/chat/completions'，所有请求都会报 InvalidUrlClientError。" >&2
        echo "       请检查 configs/.env（或环境变量）里的 API_URL。" >&2
        bad=1
    elif [[ ! "${API_URL}" =~ ^https?:// ]]; then
        echo "[fail] API_URL 不是合法的 http(s) 绝对地址：'${API_URL}'" >&2
        bad=1
    else
        case "$PROTOCOL" in
            openai)
                if [[ "${API_URL}" != */chat/completions ]]; then
                    echo "[warn] PROTOCOL=openai 但 API_URL 未以 /chat/completions 结尾，evalscope 会在其后自动追加该路径：${API_URL}/chat/completions" >&2
                fi ;;
            anthropic)
                if [[ "${API_URL}" != */messages ]]; then
                    echo "[warn] PROTOCOL=anthropic 但 API_URL 未以 /messages 结尾：${API_URL}" >&2
                fi ;;
        esac
    fi
    if [[ -z "${API_KEY:-}" ]]; then
        echo "[fail] API_KEY 未设置，请检查 configs/.env（或环境变量）。" >&2
        bad=1
    fi
    if [[ -z "${MODEL_NAME:-}" ]]; then
        echo "[fail] MODEL_NAME 未设置，请检查 configs/.env（或环境变量）。" >&2
        bad=1
    fi
    return $bad
}

# 采样温度：按 MODEL_NAME 自动决定，无需 setup_patch.sh 改 evalscope 包
#   - Kimi / moonshot 系列（thinking 模型）在 temperature=0 时输出异常，需 1.0
#   - 其他模型（deepseek/glm/minimax 等）保持 0.0，性能更稳定
#   - 用户可通过环境变量 TEMPERATURE 显式覆盖（优先级最高）
if [[ -z "${TEMPERATURE:-}" ]]; then
    case "$(echo "${MODEL_NAME:-}" | tr '[:upper:]' '[:lower:]')" in
        *kimi*|*moonshot*)  TEMPERATURE="1.0" ;;
        *)                  TEMPERATURE="0.0" ;;
    esac
fi
echo "[info] MODEL_NAME=$MODEL_NAME → temperature=$TEMPERATURE" >&2

# Excel 产物名：性能测试报告[-供应商].xlsx
# 流水线传入 PROVIDER（供应商名）；本地未设置时沿用原文件名。
perf_report_xlsx_name() {
    local vendor="${PROVIDER:-${CLIENT:-}}"
    vendor=$(printf '%s' "$vendor" | tr -d '/\\:*?"<>|' | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
    if [[ -n "$vendor" ]]; then
        printf '性能测试报告-%s.xlsx\n' "$vendor"
    else
        printf '性能测试报告.xlsx\n'
    fi
}

# 预热条数：每次测量前先发 N 条「不计入统计」的请求，把服务端 prefix cache 建好。
# 为什么需要：每档数据集是 system + 4 组公共前缀 + 唯一尾部（见 datasets_clean/META.json），
# evalscope 按行轮转取样本，前 4 条正好各命中一个前缀组、全是「首访」→ 冷启动。
# 1 并发档位只跑 20 条，这 4 条冷请求的 prefill 成本会直接摊进平均值并随输入变长放大
# （512k 实测：剔除后 outTPS 130.6→140.7，正好等于 8 并发的单流 140.5）。
# 默认 8 = 前缀组数(4) × 2 轮：第一轮建缓存，第二轮在命中状态下复核，用来兜住
# 「缓存写入有延迟」——实测 glm-5.3 前两次请求 cached_tokens=0、第 3 次才命中，
# 只预热一轮时首条正式请求仍可能落在未生效窗口里。设 0 关闭（观察冷启动成本时用）。
WARMUP_NUM="${WARMUP_NUM:-8}"
if [[ ! "$WARMUP_NUM" =~ ^[0-9]+$ ]]; then
    echo "[fail] WARMUP_NUM 必须是非负整数（预热条数），当前: $WARMUP_NUM" >&2
    exit 1
fi

# 预热 token 预算：避免超长档被 8 条翻倍（512k 一条预热就是 ~50 万 tokens prefill）。
# 按档位单条 prompt 的 token 量级裁剪条数，下限仍是「4 组各预热一次」；设 0 关闭裁剪。
WARMUP_TOKEN_BUDGET="${WARMUP_TOKEN_BUDGET:-2000000}"
if [[ ! "$WARMUP_TOKEN_BUDGET" =~ ^[0-9]+$ ]]; then
    echo "[fail] WARMUP_TOKEN_BUDGET 必须是非负整数（预热 token 预算），当前: $WARMUP_TOKEN_BUDGET" >&2
    exit 1
fi

# 预热请求的 max_tokens：默认 1，只 prefill 不 decode（见 scripts/warmup_short.py）。
# 设 0 关闭，预热沿用正式参数（等同旧行为，每条会完整生成答案）。
WARMUP_MAX_TOKENS="${WARMUP_MAX_TOKENS:-1}"
if [[ ! "$WARMUP_MAX_TOKENS" =~ ^[0-9]+$ ]]; then
    echo "[fail] WARMUP_MAX_TOKENS 必须是非负整数，当前: $WARMUP_MAX_TOKENS" >&2
    exit 1
fi
export WARMUP_MAX_TOKENS

# 档位单条 prompt 的 token 量级（用于预热预算裁剪）
bucket_prompt_tokens() {
    case "$1" in
        1k)   echo 1024 ;;
        9k)   echo 9216 ;;
        16k)  echo 16384 ;;
        32k)  echo 32768 ;;
        64k)  echo 65536 ;;
        128k) echo 131072 ;;
        200k) echo 204800 ;;
        512k) echo 524288 ;;
        1m)   echo 1048576 ;;
        *)    echo 0 ;;
    esac
}

# 实际预热条数：WARMUP_NUM 与 token 预算取小，但不少于「4 组各一次」（用户显式设更小则尊重）
warmup_for() {
    local bucket="$1"
    local n="$WARMUP_NUM"
    [[ "$n" -eq 0 ]] && { echo 0; return; }
    [[ "$WARMUP_TOKEN_BUDGET" -eq 0 ]] && { echo "$n"; return; }

    local per; per=$(bucket_prompt_tokens "$bucket")
    [[ "$per" -le 0 ]] && { echo "$n"; return; }

    local floor=4
    [[ "$n" -lt 4 ]] && floor="$n"

    local by_budget=$(( WARMUP_TOKEN_BUDGET / per ))
    [[ "$by_budget" -lt "$floor" ]] && by_budget="$floor"
    [[ "$by_budget" -lt "$n" ]] && n="$by_budget"
    echo "$n"
}

# 保存用户在 .env 中显式设置的 TOKENIZER（如果没设则为空）
_TOKENIZER_USER="${TOKENIZER:-}"

# Tokenizer 默认值仅作示例（evalscope 通过 ModelScope 加载，必须使用 ModelScope 仓库名）
TOKENIZER="${TOKENIZER:-ZhipuAI/GLM-4.6}"

# 根据 MODEL_NAME 关键词自动推断 tokenizer；
# 仅当用户未在 configs/.env 中显式设置 TOKENIZER 时才生效
# 注意：evalscope 内部用 modelscope.AutoTokenizer 加载，所有仓库名均需在 ModelScope 上存在
auto_detect_tokenizer() {
    [[ -n "$_TOKENIZER_USER" ]] && return 0  # 用户已显式设置，不覆盖
    local lower
    lower=$(echo "${MODEL_NAME:-}" | tr '[:upper:]' '[:lower:]')
    local detected=""
    case "$lower" in
        *glm*|*chatglm*)          detected="ZhipuAI/GLM-4.6" ;;
        *deepseek*|*deep-seek*)   detected="deepseek-ai/DeepSeek-V3" ;;
        # ModelScope 上的仓库是 MiniMax/MiniMax-M2；HuggingFace 的 MiniMaxAI/MiniMax-M2 在 ModelScope 会 404。
        # M4 权重尚未公开，M2/M2.7/M4 都用这份分词器计长。
        *minimax*|*mini-max*)     detected="MiniMax/MiniMax-M2" ;;
        *kimi*|*moonshot*)        detected="moonshotai/Kimi-K2-Thinking" ;;
        *qwen*|*tongyi*)          detected="Qwen/Qwen3-235B-A22B" ;;
        *hunyuan*|*hy4*)          detected="Tencent-Hunyuan/Hunyuan-A13B-Instruct" ;;
        *llama*)                  detected="LLM-Research/Meta-Llama-3.1-8B-Instruct" ;;
        *mistral*)                detected="mistralai/Mistral-7B-Instruct-v0.3" ;;
        *baichuan*)               detected="baichuan-inc/Baichuan2-13B-Chat" ;;
        *yi-*|*yi_*|*yi-l*)       detected="01ai/Yi-1.5-34B-Chat" ;;
        *gemma*|*gemini*)         detected="google/gemma-2-2b-it" ;;
        *claude*|*anthropic*)     detected="Xenova/gpt-4o" ;;  # Claude 无公开 tokenizer，用 tiktoken 近似
        *gpt*|*openai*)           detected="Xenova/gpt-4o" ;;
        *phi-*|*phi_*|*phi3*)     detected="microsoft/Phi-3-mini-4k-instruct" ;;
    esac
    if [[ -n "$detected" ]]; then
        TOKENIZER="$detected"
        echo "[info] 根据 MODEL_NAME ($MODEL_NAME) 自动选择 tokenizer: $TOKENIZER" >&2
    fi
}

# 超长档位（512k/1m）数据集是用 GLM-4.6 分词器构建并按固定区间（见 bucket_range）过滤的。
# 若压测时按被测模型自动换成别家分词器（如 DeepSeek-V3，对中文计数会少数个百分点），
# 样本会整体落到区间下限以下，被全部过滤，报 "produced no conversations"。
# 因此这些档位的 token 计数/过滤固定使用数据集构建时的分词器，与被测模型无关。
# 优先级：DATASET_TOKENIZER（显式指定）> 用户显式设置的 TOKENIZER > 默认 GLM-4.6（ModelScope: ZhipuAI/GLM-4.6）。
LONG_BUCKETS="512k 1m"
DATASET_TOKENIZER_DEFAULT="ZhipuAI/GLM-4.6"

bucket_tokenizer() {
    local bucket="$1" b
    for b in $LONG_BUCKETS; do
        if [[ "$bucket" == "$b" ]]; then
            if [[ -n "${DATASET_TOKENIZER:-}" ]]; then
                echo "$DATASET_TOKENIZER"
            elif [[ -n "$_TOKENIZER_USER" ]]; then
                echo "$TOKENIZER"
            else
                echo "$DATASET_TOKENIZER_DEFAULT"
            fi
            return 0
        fi
    done
    echo "$TOKENIZER"
}

# ---- 检测并安装缺失依赖 ----
ensure_perf_deps() {
    local missing=()
    # evalscope（CLI 命令检测）
    if ! evalscope --version &>/dev/null; then
        missing+=("evalscope[perf]")
    fi
    # Python 包检测
    for pkg in openpyxl transformers modelscope tiktoken sentencepiece; do
        python3 -c "import $pkg" 2>/dev/null || missing+=("$pkg")
    done
    if [[ ${#missing[@]} -gt 0 ]]; then
        echo "[deps] 缺少依赖: ${missing[*]}，正在安装..."
        python3 -m pip install -r requirements.txt -q --root-user-action=ignore || {
            python3 -m pip install -r requirements.txt -q --force-reinstall --root-user-action=ignore || {
                echo "[fail] 依赖安装失败，请手动执行: pip install -r requirements.txt"
                exit 1
            }
        }
        echo "[deps] 依赖安装完成"
    fi
}

# ---- 检测 tokenizer 本地缓存，未缓存则自动下载 ----
# 用户无需手动执行 setup_tokenizer.py；首次压测时自动从 ModelScope 下载（与 evalscope 加载源一致）
ensure_tokenizer_cached() {
    # 可选参数 $1：指定要检查的 tokenizer；缺省为全局 $TOKENIZER
    local tok="${1:-$TOKENIZER}"
    [[ -z "$tok" ]] && return 0
    # 用 modelscope 的 local_files_only=True 探测缓存（与 evalscope 一致）；未命中则触发下载
    python3 - "$tok" "$KIT_DIR/scripts/setup_tokenizer.py" <<'PY'
import sys, os, subprocess
tok_name = sys.argv[1]
setup_script = sys.argv[2]
try:
    from modelscope import AutoTokenizer
    try:
        AutoTokenizer.from_pretrained(tok_name, trust_remote_code=True, local_files_only=True)
    except AttributeError as e:
        if "max_position_embeddings" in str(e):
            AutoTokenizer.from_pretrained(tok_name, trust_remote_code=False, local_files_only=True)
        else:
            raise
    print(f"  [tokenizer] 已缓存 (modelscope): {tok_name}")
except Exception:
    print(f"  [tokenizer] 未缓存，开始从 ModelScope 下载 {tok_name} ...")
    # 调用 setup_tokenizer.py 完成下载并校验可离线加载（显式传入目标 tokenizer 名）
    ret = subprocess.call(["python3", setup_script], env={**os.environ, "TOKENIZER": tok_name})
    if ret != 0:
        print(f"  [tokenizer] 下载失败，请检查网络或确认仓库名在 ModelScope 存在: {tok_name}", file=sys.stderr)
        sys.exit(1)
    print(f"  [tokenizer] 下载完成: {tok_name}")
PY
}

# ---- bucket -> token 区间 ----
bucket_range() {
    case "$1" in
        1k)   echo "870 1228" ;;
        9k)   echo "8000 11000" ;;
        16k)  echo "14000 18000" ;;
        32k)  echo "28000 36000" ;;
        64k)  echo "56000 72000" ;;
        128k) echo "112000 144000" ;;
        200k) echo "180000 220000" ;;
        512k) echo "500000 540000" ;;
        1m)   echo "980000 1030000" ;;
        *) echo "0 999999" ;;
    esac
}

# ---- 档位单条 token 估算（取区间上界，保守）----
bucket_tokens() {
    local r=($(bucket_range "$1"))
    echo "${r[1]}"
}

# ---- 档位并发上限（按实测上下文/TPM 能力约定，超出的并发阶梯不跑）----
# 说明：32k 及以下沿用全局梯度的 128 上限；超长档位按实测能力收敛。
# 注意：下列档位在实测中 TPM 会超过 1000 万（64k×64 约 1251 万、128k×32 约 1317 万、
# 200k×16 约 1300 万），如被测网关有硬性 TPM 配额，高并发点会返回 429。
bucket_max_parallel() {
    case "$1" in
        1k|9k|16k|32k) echo 128 ;;
        64k)  echo 64 ;;   # 128 并发删掉
        128k) echo 32 ;;   # 64/128 并发删掉
        200k) echo 16 ;;   # 32/64/128 并发删掉
        512k) echo 8 ;;    # 32/64/128 并发删掉
        1m)   echo 8 ;;    # 32/64/128 并发删掉
        # 未知档位返回失败，由调用方跳过，避免拼错档位名时静默按 128 并发去跑
        *)    return 1 ;;
    esac
}

# ---- 档位补充并发（不在全局梯度里、但某档位需要单独补的并发点）----
# 200k 在 8 与 32 之间补 16：观察中长上下文的中段拐点。
# 仅在未显式设置 CONCURRENCY_LADDER 时生效；显式指定梯度时以用户给定的为准。
bucket_extra_parallels() {
    case "$1" in
        200k) echo 16 ;;
        *)    echo "" ;;
    esac
}

cmd_check() {
    auto_detect_tokenizer
    echo "[check] python3..."
    python3 --version
    echo "[check] evalscope..."
    evalscope --version || { echo "[fail] evalscope 未安装：pip install evalscope[perf]"; exit 1; }
    echo "[check] python deps..."
    python3 -c "import openpyxl, sqlite3" \
        && echo "  OK: openpyxl/sqlite3" \
        || { echo "[fail] 缺少依赖：pip install openpyxl"; exit 1; }
    echo "[check] tokenizer..."
    if [[ -n "$TOKENIZER" ]]; then
        ensure_tokenizer_cached
    else
        echo "  [warn] TOKENIZER 未设置，请在 configs/.env 中指定 tokenizer 仓库名"
    fi
    echo "[check] datasets... (DATASET_DIR=$DATASET_DIR)"
    for f in 1k 9k 16k 32k 64k 128k 200k 512k 1m; do
        if [[ -f "${DATASET_DIR}/perf_zh_${f}.jsonl" ]]; then
            sz=$(du -h "${DATASET_DIR}/perf_zh_${f}.jsonl" | cut -f1)
            echo "  OK: perf_zh_${f}.jsonl ($sz)"
        else
            echo "  [warn] 缺失: ${DATASET_DIR}/perf_zh_${f}.jsonl"
        fi
    done
    echo "[check] configs/.env..."
    [[ -f "$ROOT_DIR/configs/.env" ]] && echo "  OK" || echo "  [warn] 不存在，请 cp configs/env.example configs/.env"
    echo "[check] API_URL / API_KEY / MODEL_NAME..."
    [[ -n "$API_URL" && -n "$API_KEY" && -n "$MODEL_NAME" ]] \
        && echo "  OK (API端点、Key、模型名均已设置)" \
        || echo "  [warn] 缺少 API_URL/API_KEY/MODEL_NAME 中的一项或多项，请检查 configs/.env"
    echo "[check] PROTOCOL..."
    case "$PROTOCOL" in
        openai)    echo "  OK: $PROTOCOL（perf 支持）" ;;
        anthropic) echo "  OK: $PROTOCOL（perf 支持，Claude 系列）" ;;
        *) { echo "  [fail] perf 仅支持 openai / anthropic 协议，当前 PROTOCOL=$PROTOCOL"; exit 1; } ;;
    esac
}

cmd_bench() {
    ensure_perf_deps
    auto_detect_tokenizer
    ensure_tokenizer_cached
    local bucket="$1"
    local n="${2:-500}"
    local p="${3:-10}"
    local ds="${DATASET_DIR}/perf_zh_${bucket}.jsonl"
    [[ ! -f "$ds" ]] && { echo "数据集不存在: $ds"; exit 1; }
    validate_conn || exit 1

    local range=($(bucket_range "$bucket"))
    local minlen=${range[0]} maxlen=${range[1]}
    local tok; tok=$(bucket_tokenizer "$bucket")
    if [[ "$tok" != "$TOKENIZER" ]]; then
        echo "[info] 档位 $bucket 使用数据集构建分词器: $tok（模型分词器: $TOKENIZER）" >&2
        ensure_tokenizer_cached "$tok"
    fi
    local ts=$(date +%Y%m%d-%H%M%S)
    local run_tag="perf-${bucket}-p${p}-${ts}"
    local out="results/${run_tag}"
    mkdir -p "$out"

    local wn; wn=$(warmup_for "$bucket")
    echo "[bench] model=$MODEL_NAME bucket=$bucket parallel=$p number=$n warmup=$wn warmup_max_tokens=$WARMUP_MAX_TOKENS"
    echo "        url=$API_URL"
    echo "        tokenizer=$tok"
    echo "        out=$out"
    echo ""

    evalscope perf \
        --model "$MODEL_NAME" --api "$PROTOCOL" \
        --tokenizer-path "$tok" \
        --url "$API_URL" --api-key "$API_KEY" \
        --temperature "$TEMPERATURE" \
        --headers Accept-Encoding=identity \
        --parallel "$p" --number "$n" \
        --dataset custom_multi_turn \
        --dataset-path "$ds" \
        --min-prompt-length "$minlen" --max-prompt-length "$maxlen" \
        --max-tokens 4096 --multi-turn --max-turns 1 \
        --warmup-num "$wn" \
        --connect-timeout 60 --read-timeout 600 --db-commit-interval 5 \
        --outputs-dir "$out" --no-timestamp --no-test-connection \
        2>&1 | tee "$out/run.log"

    echo ""
    echo "[done] 结果目录: $KIT_DIR/$out"

    # 报告出口（跑完才会到这里；Ctrl+C 中断会直接终止脚本，不生成报告）：
    #   性能测试报告.html = 阅读版：总体结论 + 并发梯度矩阵 + 失败原因聚合 + 失败请求逐条明细
    #   性能测试报告[-供应商].xlsx = 指标交付版：「性能指标」45 列聚合指标 + 「失败请求详情」sheet（14 列）
    # 先重算命中率，报告才能显示真实值（evalscope 流式 usage 解析有缺陷，
    # DeepSeek 把 usage 挂在有 choices 的 chunk 上，原生 KV Cache Hit Rate 恒为 0）。
    # 响应体内有 usage 明细 → 重算并写回 summary；没有明细 → 沿用 summary 原生值，不写回
    echo "[report] 重算缓存命中率（有明细则写回 summary，无明细沿用原生值）..."
    python3 scripts/patch_cache_metrics.py --results-dir results \
        --filter "$run_tag" \
        --write-back \
        --out "$out/缓存命中率.csv" \
        2>&1 | tail -5 || echo "[warn] 命中率重算失败，可手动运行: python3 scripts/patch_cache_metrics.py --write-back"
    echo "[report] 生成性能测试报告 ..."
    python3 scripts/gen_perf_dashboard.py \
        --run-dir "$out" \
        --title "${MODEL_NAME} 性能压测报告 (${bucket})" \
        --model "$MODEL_NAME" \
        --admission-model "$ADMISSION_MODEL" \
        --admission-ratio "$ADMISSION_RATIO" \
        --out "$out/性能测试报告.html" \
        2>&1 | tail -3 || echo "[warn] 报告生成失败，可手动运行: python3 scripts/gen_perf_dashboard.py --run-dir $out"
    local xlsx_name
    xlsx_name=$(perf_report_xlsx_name)
    echo "[report] 生成 Excel 指标报告 ..."
    python3 scripts/gen_report_from_db.py --results-dir results \
        --filter "$run_tag" \
        ${MODEL_NAME:+--model "$MODEL_NAME"} \
        --admission-model "$ADMISSION_MODEL" \
        --admission-ratio "$ADMISSION_RATIO" \
        ${CLIENT:+--client "$CLIENT"} \
        ${API_URL:+--api-url "$API_URL"} \
        --no-tpm-html \
        --out "$out/$xlsx_name" \
        2>&1 | tail -3 || echo "[warn] Excel 报告生成失败，可手动运行: python3 scripts/gen_report_from_db.py --results-dir results --filter $run_tag"
    echo "[report] 📄 报告(HTML): $out/性能测试报告.html"
    echo "[report] 📊 报告(Excel): $out/$xlsx_name"
}

cmd_report() {
    # 手动补报告：参数直接透传给 gen_perf_dashboard.py
    # 例: bash run.sh report --run-dir results/perf-1k-20260831-2143 --model glm-5.3-flash
    python3 scripts/gen_perf_dashboard.py "$@"
}

# ---- 并发梯度 → 默认请求数 ----
parallel_number() {
    case "$1" in
        1)   echo 20  ;;
        4)   echo 40  ;;
        8)   echo 60  ;;
        16)  echo 80  ;;
        32)  echo 120 ;;
        64)  echo 200 ;;
        128) echo 400 ;;
        *)   echo 100 ;;
    esac
}

# ---- 从 benchmark_summary.json 提取成功率（跑完后用）----
extract_success_rate() {
    local summary_file="$1"
    python3 -c "
import json, sys
with open('$summary_file') as f:
    d = json.load(f)
total = d.get('Total Requests', 0)
success = d.get('Success Requests', 0)
print(f'{success / max(total, 1) * 100:.2f}')
" 2>/dev/null || echo "0"
}

# ---- 全档位压测（梯度递进 + 冷却）----
# 说明：只在全部 bucket 正常跑完后自动生成报告。
# 若中途 Ctrl+C 中断或异常失败，请手动运行: bash run.sh report --client "供应商名称"
cmd_bench_all() {
    ensure_perf_deps
    validate_conn || exit 1
    auto_detect_tokenizer
    ensure_tokenizer_cached

    # 1m 档暂停默认压测（数据集保留），显式 BUCKETS=...1m 或 bench 1m 仍可运行
    local buckets="${BUCKETS:-1k 9k 16k 32k 64k 128k 200k 512k}"
    # 显式设置 CONCURRENCY_LADDER 时以用户梯度为准，不再追加档位专用并发。
    local ladder_user="${CONCURRENCY_LADDER:-}"
    local conc_ladder="${ladder_user:-1 8 32 64 128}"
    # TPM 预算（tokens/min）：0 = 不限制（默认）。
    # 注意：该预算按「单条 token × 并发」折算并发上限，等价于假设每条请求耗时 60 秒；
    # 实测单条远快于 60 秒时，真实 TPM 会是预览值的 60/耗时 倍，不能当作硬限流使用。
    # 需要严格限流请直接用 evalscope 的 --rate（每秒请求数）。
    # 按被测网关实际 TPM 设置，例如 TokenHub minimax-m3.1-flash 为 100 万。
    local tpm_budget="${TPM_BUDGET:-0}"
    local cooldown="${BUCKET_COOLDOWN:-120}"
    # 成功率早停阈值（百分比，默认 0=关闭；设为非 0 值如 99.9 开启）
    # 参考 benjaminswu-perf 分支：某档并发跑完后成功率低于阈值 → 跳过该 bucket 剩余并发
    local sr_min="${SUCCESS_RATE_MIN:-0}"

    local -a bucket_arr=($buckets)
    local -a conc_arr=($conc_ladder)
    local total=${#bucket_arr[@]} idx=0
    local n_done=0 n_fail=0
    local -a group_runs=()   # 本次跑出的 run 目录名，用于 Excel 汇总时排除历史结果

    local ts; ts=$(date +%Y%m%d-%H%M%S)
    local group_dir="results/_group_${ts}"
    mkdir -p "$group_dir"
    local group_log="$group_dir/group.log"

    tlog() { echo -e "$*" | tee -a "$group_log"; }

    tlog "========================================================="
    tlog "  全档位压测（梯度递进模式）"
    tlog "  Model    : $MODEL_NAME"
    tlog "  URL      : $API_URL"
    tlog "  Buckets  : $buckets"
    tlog "  并发梯度 : $conc_ladder"
    tlog "  档间冷却 : ${cooldown}s"
    tlog "  成功率早停阈值: ${sr_min}% (SUCCESS_RATE_MIN，设 0 关闭)"
    tlog "  分桶准入比例  : ${ADMISSION_RATIO} (ADMISSION_RATIO，TPS/TTFT 相对基准，默认 0.6)"
    tlog "  准入判定模型  : ${ADMISSION_MODEL:-（空，将回退报告内模型名）} (ADMISSION_MODEL/TARGET_MODEL，需与准入表标准名一致)"
    tlog "  Group dir: $group_dir"
    tlog "========================================================="

    for label in "${bucket_arr[@]}"; do
        idx=$((idx+1))
        local ds="${DATASET_DIR}/perf_zh_${label}.jsonl"
        if [[ ! -f "$ds" ]]; then
            tlog "⚠ [$label] 数据集不存在: $ds，跳过"
            continue
        fi

        # 并发上限 = 档位能力约定（bucket_max_parallel），若启用 TPM 预算则取更小者
        local once_tokens=$(bucket_tokens "$label")
        local max_par
        if ! max_par=$(bucket_max_parallel "$label"); then
            tlog "❌ [$label] 未知档位，可用档位: 1k 9k 16k 32k 64k 128k 200k 512k 1m（1m 不在默认 bench-all 内，需 BUCKETS 显式指定），跳过"
            continue
        fi
        local tpm_par=999999
        if [[ "$tpm_budget" -gt 0 ]]; then
            tpm_par=$(( tpm_budget / once_tokens ))
            [[ $tpm_par -lt $max_par ]] && max_par=$tpm_par
        fi
        local -a cur_conc=()
        for p in "${conc_arr[@]}"; do
            [[ $p -le $max_par ]] && cur_conc+=("$p")
        done
        # 未显式指定梯度时，补该档位专用并发（如 200k 的 16）
        if [[ -z "$ladder_user" ]]; then
            local extra
            for extra in $(bucket_extra_parallels "$label"); do
                [[ $extra -le $max_par ]] && cur_conc+=("$extra")
            done
        fi
        # 无论梯度来自默认值还是用户输入，都去重升序，保证并发从小到大依次压测
        if [[ ${#cur_conc[@]} -gt 1 ]]; then
            mapfile -t cur_conc < <(printf '%s\n' "${cur_conc[@]}" | sort -n -u)
        fi
        if [[ ${#cur_conc[@]} -eq 0 ]]; then
            tlog "⏭ [$label] 并发上限 ${max_par}（单条 ${once_tokens} token，TPM 预算 ${tpm_budget}/min）低于梯度最小值，跳过该档位"
            continue
        fi

        tlog ""
        tlog "========== [$idx/$total] bucket=$label  并发梯度: ${cur_conc[*]}（单条 ${once_tokens} token，并发上限 ${max_par}）(早停阈值: 成功率<${sr_min}%) =========="

        local tok; tok=$(bucket_tokenizer "$label")
        if [[ "$tok" != "$TOKENIZER" ]]; then
            tlog "[info] 档位 $label 使用数据集构建分词器: $tok（模型分词器: $TOKENIZER）"
            ensure_tokenizer_cached "$tok"
        fi

        local bucket_stopped=0
        for p in "${cur_conc[@]}"; do
            local n_var="N_${label}"
            local n="${!n_var:-$(parallel_number "$p")}"
            # 仅在启用 TPM 预算时，请求数才按单分钟可发条数收敛（显式 N_<label> 优先）
            if [[ -z "${!n_var:-}" && "$tpm_budget" -gt 0 && $n -gt $tpm_par ]]; then
                n=$tpm_par
            fi

            tlog "---------- [bucket=$label parallel=$p number=$n] ----------"

            local range=($(bucket_range "$label"))
            local minlen=${range[0]} maxlen=${range[1]}
            # 带并发号 + 秒级时间戳，避免同一 bucket 两个并发点在同一分钟内结束导致目录冲突
            local run_ts=$(date +%Y%m%d-%H%M%S)
            local out="results/perf-${label}-p${p}-${run_ts}"
            mkdir -p "$out"

            local wn; wn=$(warmup_for "$label")
            tlog "[bench] model=$MODEL_NAME bucket=$label parallel=$p number=$n warmup=$wn warmup_max_tokens=$WARMUP_MAX_TOKENS"
            tlog "        out=$out"

            # stdbuf 让 evalscope 输出无缓冲，tee 同时写日志和控制台（QCI 可实时看到进度）
            stdbuf -oL -eL evalscope perf \
        --model "$MODEL_NAME" --api "$PROTOCOL" \
        --tokenizer-path "$tok" \
        --url "$API_URL" --api-key "$API_KEY" \
        --temperature "$TEMPERATURE" \
        --headers Accept-Encoding=identity \
        --parallel "$p" --number "$n" \
        --dataset custom_multi_turn \
        --dataset-path "$ds" \
        --min-prompt-length "$minlen" --max-prompt-length "$maxlen" \
        --max-tokens 4096 --multi-turn --max-turns 1 \
        --warmup-num "$wn" \
        --connect-timeout 60 --read-timeout 600 --db-commit-interval 5 \
        --outputs-dir "$out" --no-timestamp --no-test-connection \
        2>&1 | tee "$out/run.log" &
            local pid=$!
            tlog "[bench] PID=$pid  日志: $out/run.log"

            # tee 的 PID 是 $pid，evalscope 是子进程；等待 tee 结束（evalscope 结束后 tee 也会结束）
            # 不做运行中 kill——参考 benjaminswu-perf：等 evalscope 自然跑完再判断成功率
            local tee_pid=$pid
            local wait_secs=0
            while kill -0 "$tee_pid" 2>/dev/null; do
                sleep 30
                wait_secs=$((wait_secs+30))
                tlog "⏳ [$label/p=$p] 仍在运行 ... 已等待 ${wait_secs}s (PID=$pid)"
            done
            tlog "⏳ [$label/p=$p] 已结束，耗时 ${wait_secs}s"

            # 软链必须用相对 group 目录的路径：$out 是 results/perf-xxx，
            # 写成 "$out" 会被解析成 results/_group_xxx/results/perf-xxx（不存在），
            # 导致组目录下扫不到 benchmark_data.db、汇总 HTML 生成失败。
            ln -sfn "../$(basename "$out")" "$group_dir/$(basename "$out")"
            group_runs+=("$(basename "$out")")

            # 跑完后从 benchmark_summary.json 提取成功率，判断是否早停
            local summary
            summary=$(find "$out" -maxdepth 4 -name benchmark_summary.json 2>/dev/null | head -1)
            if [[ -n "$summary" ]]; then
                local sr
                sr=$(extract_success_rate "$summary")
                tlog "✅ [$label/p=$p] done → 成功率=${sr}%"
                n_done=$((n_done+1))

                # 成功率 < 阈值 → 早停该 bucket（统一用 awk 做浮点比较，避免依赖 bc）
                if [[ -z "$sr_min" ]] || awk "BEGIN{exit !($sr_min <= 0)}"; then
                    :  # 阈值为 0 或未设置，关闭早停
                elif awk "BEGIN{exit !($sr < $sr_min)}"; then
                    tlog "🛑 [$label/p=$p] 成功率 ${sr}% < ${sr_min}%，停止该 bucket 剩余更高并发，切换下一个 bucket"
                    bucket_stopped=1; break
                fi
            else
                tlog "❌ [$label/p=$p] 未生成 benchmark_summary.json (查看 $out/run.log)"
                n_fail=$((n_fail+1)); bucket_stopped=1; break
            fi
        done

        if [[ $bucket_stopped -eq 0 ]]; then
            tlog "✅ [$label] 全部并发级别完成（未触发早停）"
        fi

        if [[ $idx -lt $total && $cooldown -gt 0 ]]; then
            tlog "⏸  bucket cooldown ${cooldown}s before next bucket ..."
            sleep "$cooldown"
        fi
    done

    tlog ""
    tlog "========================================================="
    tlog "  完成: $n_done  失败: $n_fail"
    tlog "  Group dir: $group_dir"
    tlog "  日志: $group_log"
    tlog "========================================================="

    # 报告出口：跨档位汇总性能测试报告.html（阅读版）+ 性能测试报告[-供应商].xlsx（指标交付版）
    # （--run-dir 指向组目录；gen_perf_dashboard 的 os.walk 已开启 followlinks，
    #   组目录内的 run 软链可正常扫描，且不会混入 results/ 下其他历史 run）
    # 只统计本次跑出的 run：否则 results/ 下的历史构建会被一起算进交付表格
    # （必须在命中率重算之前定义，否则 --filter 为空会扫描全部历史 run）
    local -a xlsx_filter=()
    if [[ ${#group_runs[@]} -gt 0 ]]; then
        xlsx_filter=(--filter "${group_runs[@]}")
    fi
    tlog "[report] 重算缓存命中率（有明确 usage 明细则写回 summary，无明细沿用原生值）..."
    python3 scripts/patch_cache_metrics.py --results-dir results \
        ${xlsx_filter[@]+"${xlsx_filter[@]}"} \
        --write-back \
        --out "$group_dir/缓存命中率.csv" \
        2>&1 | tee -a "$group_log" || tlog "[warn] 命中率重算失败，可手动运行: python3 scripts/patch_cache_metrics.py --write-back"
    tlog "[report] 生成性能测试报告 ..."
    python3 scripts/gen_perf_dashboard.py \
        --run-dir "$group_dir" \
        --title "${MODEL_NAME} 性能压测报告 (全档位 ${ts})" \
        --model "$MODEL_NAME" \
        --admission-model "$ADMISSION_MODEL" \
        --admission-ratio "$ADMISSION_RATIO" \
        --out "$group_dir/性能测试报告.html" \
        2>&1 | tee -a "$group_log" || tlog "[warn] 报告生成失败，可手动运行: bash run.sh report --run-dir $group_dir"
    local xlsx_name
    xlsx_name=$(perf_report_xlsx_name)
    tlog "[report] 生成 Excel 指标报告 ..."
    python3 scripts/gen_report_from_db.py --results-dir results \
        ${xlsx_filter[@]+"${xlsx_filter[@]}"} \
        ${MODEL_NAME:+--model "$MODEL_NAME"} \
        --admission-model "$ADMISSION_MODEL" \
        --admission-ratio "$ADMISSION_RATIO" \
        ${CLIENT:+--client "$CLIENT"} \
        ${API_URL:+--api-url "$API_URL"} \
        --no-tpm-html \
        --out "$group_dir/$xlsx_name" \
        2>&1 | tee -a "$group_log" || tlog "[warn] Excel 报告生成失败，可手动运行: bash run.sh report"


    tlog ""
    if [[ -f "$group_dir/性能测试报告.html" ]]; then
        tlog "📄 报告(HTML): $group_dir/性能测试报告.html"
    else
        tlog "⚠ 报告(HTML) 未生成，原因见 $group_log（可用 bash run.sh report --run-dir $group_dir 补）"
    fi
    if [[ -f "$group_dir/$xlsx_name" ]]; then
        tlog "📊 报告(Excel): $group_dir/$xlsx_name"
    else
        tlog "⚠ 报告(Excel) 未生成，原因见 $group_log"
    fi
}

main() {
    local sub="${1:-help}"
    shift || true
    case "$sub" in
        check)     cmd_check ;;
        bench)     cmd_bench "$@" ;;
        bench-all) cmd_bench_all "$@" ;;
        report)    cmd_report "$@" ;;
        *) sed -n '2,25p' "$0" | grep -E '^# '; exit 0 ;;
    esac
}

main "$@"
