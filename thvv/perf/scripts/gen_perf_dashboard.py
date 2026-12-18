#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""性能压测报告生成器（唯一报告出口，对齐效果评测的单 HTML 形态）。

输出的 性能测试报告.html 为单文件、无外部依赖（无 CDN / 无 JS 库），离线可直接打开：
  一、总体结论        指标卡片 + 处置建议
  二、并发梯度对比    按并发梯度做矩阵，一行一个并发档，横向比指标
  三、失败分析        失败原因聚合统计（不再逐条罗列）
  四、失败请求明细    逐条罗列所有失败请求（HTTP状态码 / 供应商请求 ID /
                      请求Body / 响应Body / TTFT / TTLT）

用法:
  python3 scripts/gen_perf_dashboard.py --results-dir results --out 性能测试报告.html
  python3 scripts/gen_perf_dashboard.py --run-dir results/perf-1k-20260831-2143
"""
from __future__ import annotations

import argparse
import base64
from collections import Counter, defaultdict
import json
import math
import os
from pathlib import Path
import pickle
import re
import sqlite3
import sys
from typing import Any

# SLA 判定与 Excel 报告共用同一套阈值（同目录脚本）
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sla_eval as _sla_eval  # 取运行期 ADMISSION_RATIO（set_admission_ratio 会改模块变量）
from sla_eval import (
    DEFAULT_ADMISSION_RATIO,
    FIELD_AVG_RATE,
    FIELD_AVG_TTFT,
    FIELD_CACHE_HIT,
    FIELD_P5_RATE,
    FIELD_P50_RATE,
    FIELD_P50_TTFT,
    FIELD_P90_TTFT,
    FIELD_P95_TTFT,
    FIELD_SUCCESS,
    admission_model_key,
    admission_ratio_text,
    evaluate_report_row,
    set_admission_ratio,
)

# 报告标红字段 → HTML data-field / 前端脚本使用的短键
_FIELD_KEYS = {
    FIELD_SUCCESS: "success",
    FIELD_AVG_TTFT: "avg_ttft",
    FIELD_P90_TTFT: "p90_ttft",
    FIELD_AVG_RATE: "avg_rate",
    FIELD_P50_TTFT: "p50_ttft",
    FIELD_P95_TTFT: "p95_ttft",
    FIELD_P50_RATE: "p50_rate",
    FIELD_P5_RATE: "p5_rate",
    FIELD_CACHE_HIT: "cache_hit",
}


def find_dbs(root: str) -> list[tuple[str, str, int, int, str]]:
    """在结果目录下递归查找 benchmark_data.db。

    返回 (db路径, bucket, parallel, number, vendor) 元组列表。
    目录约定：.../perf-<bucket>-<ts>/<vendor>/parallel_<p>_number_<n>/benchmark_data.db
    """
    found = []
    for dirpath, _dirs, files in os.walk(root, followlinks=True):
        if "benchmark_data.db" not in files:
            continue
        db = os.path.join(dirpath, "benchmark_data.db")
        parts = dirpath.replace("\\", "/").split("/")
        bucket = parallel = number = vendor = ""
        for part in parts:
            m = re.match(r"^perf-([0-9a-zA-Z]+)-(?:p\d+-)?\d{8}-\d{4,6}$", part)
            if m:
                bucket = m.group(1)
            m = re.match(r"^parallel_(\d+)_number_(\d+)$", part)
            if m:
                parallel, number = int(m.group(1)), int(m.group(2))
        # vendor 是 parallel_xx_number_xx 的上一级
        if "parallel_" in dirpath:
            vendor = os.path.basename(os.path.dirname(dirpath))
        found.append((db, bucket or "?", parallel or 0, number or 0, vendor or "?"))
    return sorted(found, key=lambda x: (x[1], x[2]))


def load_rows(db: str) -> list[dict]:
    try:
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("SELECT * FROM result")
        rows = [dict(r) for r in cur.fetchall()]
        # 附带 summary 的命中率（由 patch_cache_metrics.py 回写；evalscope 原生恒为 0）
        try:
            _sj = os.path.join(os.path.dirname(db), "benchmark_summary.json")
            with open(_sj, encoding="utf-8") as _f:
                _hp = json.load(_f).get("KV Cache Hit Rate (%)")
            for _r in rows:
                _r["_cache_hit_pct"] = _hp
        except Exception:
            pass
        conn.close()
        return rows
    except sqlite3.Error:
        return []


def bucket_tokens(bucket: str) -> int:
    """档位标签 -> 大致 token 数，用于按输入长度排序（1k < 9k < 16k < ... < 1m）。"""
    m = re.fullmatch(r"(\d+)([km])", bucket or "")
    if not m:
        return 1 << 60
    n = int(m.group(1))
    return n * (1024 if m.group(2) == "k" else 1024 * 1024)


def _mean(vals: list[float]) -> float | None:
    vals = [v for v in vals if v is not None]
    return sum(vals) / len(vals) if vals else None


def _pct(sorted_vals: list[float], p: float) -> float | None:
    """分位数（线性插值），与 gen_report_from_db.py xlsx 口径一致。"""
    if not sorted_vals:
        return None
    k = (len(sorted_vals) - 1) * p / 100.0
    f, c = math.floor(k), math.ceil(k)
    if f == c:
        return sorted_vals[f]
    return sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f)


def compute_stats(rows: list[dict]) -> dict:
    """从原始行计算聚合指标。"""
    total = len(rows)
    ok_rows = [r for r in rows if int(r.get("success") or 0) == 1]
    fail_rows = [r for r in rows if int(r.get("success") or 0) != 1]

    lat, ttft, tpot, rates, itl = [], [], [], [], []
    prompt_tok, compl_tok = [], []
    for r in ok_rows:
        v = r.get("latency")
        if v is not None:
            lat.append(float(v))
        v = r.get("first_chunk_latency")
        if v is not None:
            ttft.append(float(v))
        v = r.get("time_per_output_token")
        if v is not None:
            tpot.append(float(v))
        v = r.get("prompt_tokens")
        if v is not None:
            prompt_tok.append(float(v))
        v = r.get("completion_tokens")
        if v is not None:
            compl_tok.append(float(v))
        # Rate(t/s)：completion / (latency - ttft)，条件与 xlsx 口径一致
        if r.get("completion_tokens") is not None and r.get("latency") is not None:
            c = float(r["completion_tokens"] or 0)
            lat_val = float(r["latency"] or 0)
            t = float(r["first_chunk_latency"] or 0)
            if c >= 5 and (lat_val - t) >= 0.1:
                rates.append(c / (lat_val - t))
        # ITL：inter_token_latencies JSON 列表
        v = r.get("inter_token_latencies")
        if v:
            try:
                vals = json.loads(v) if isinstance(v, str) else v
                if isinstance(vals, list):
                    itl.extend(x for x in vals if isinstance(x, (int, float)))
            except (json.JSONDecodeError, TypeError):
                pass

    lat_s, ttft_s = sorted(lat), sorted(ttft)
    itl_s, rates_s = sorted(itl), sorted(rates)
    total_out = sum(compl_tok)
    total_in = sum(prompt_tok)

    # 墙钟吞吐：与 xlsx 相同，max(completed_time) - min(start_time)
    starts = [float(r["start_time"]) for r in ok_rows if r.get("start_time") is not None]
    ends = [float(r["completed_time"]) for r in ok_rows if r.get("completed_time") is not None]
    wall = (max(ends) - min(starts)) if starts and ends and max(ends) > min(starts) else 0.0
    output_tps = (total_out / wall) if wall > 0 else None
    input_tps = (total_in / wall) if wall > 0 else None
    tpm = (output_tps + input_tps) * 60 if (output_tps is not None and input_tps is not None) else None
    lat_mean = _mean(lat)

    return {
        "total": total,
        "success": len(ok_rows),
        "failed": len(fail_rows),
        "success_rate": (len(ok_rows) / total) if total else 0.0,
        # TTFT（首 token 时延）
        "ttft_mean": _mean(ttft),
        "ttft_min": min(ttft) if ttft else None,
        "ttft_max": max(ttft) if ttft else None,
        "ttft_p50": _pct(ttft_s, 50),
        "ttft_p90": _pct(ttft_s, 90),
        "ttft_p95": _pct(ttft_s, 95),
        "ttft_p99": _pct(ttft_s, 99),
        # TTLT（总时延）
        "latency_mean": lat_mean,
        "latency_p50": _pct(lat_s, 50),
        "latency_p90": _pct(lat_s, 90),
        "latency_p95": _pct(lat_s, 95),
        "latency_p99": _pct(lat_s, 99),
        # Rate（生成速率）与 ITL（token 间隔）
        "rate_mean": _mean(rates),
        "rate_p5": _pct(rates_s, 5),
        "rate_p50": _pct(rates_s, 50),
        "rate_p90": _pct(rates_s, 90),
        "rate_p95": _pct(rates_s, 95),
        "rate_p99": _pct(rates_s, 99),
        "itl_mean": _mean(itl),
        "itl_p50": _pct(itl_s, 50),
        "itl_p90": _pct(itl_s, 90),
        "itl_p95": _pct(itl_s, 95),
        "itl_p99": _pct(itl_s, 99),
        # Tokens
        "prompt_tokens_mean": _mean(prompt_tok),
        "completion_tokens_mean": _mean(compl_tok),
        "total_tokens": int(total_in + total_out),
        "cached_tokens_mean": (
            ((_mean(prompt_tok) or 0) * _hp / 100)
            if (
                _hp := next(
                    (r.get("_cache_hit_pct") for r in ok_rows if r.get("_cache_hit_pct") is not None),
                    None,
                )
            ) is not None
            else None
        ),
        "cache_hit_ratio": (
            (_hp / 100)
            if (
                _hp := next(
                    (r.get("_cache_hit_pct") for r in ok_rows if r.get("_cache_hit_pct") is not None),
                    None,
                )
            ) is not None
            else None
        ),
        # 吞吐（墙钟口径）与总时延
        "avg_total_ms": (lat_mean * 1000) if lat_mean is not None else None,
        "output_tps": output_tps,
        "input_tps": input_tps,
        "output_tpm": (output_tps * 60) if output_tps is not None else None,
        "input_tpm": (input_tps * 60) if input_tps is not None else None,
        "tpm": tpm,
        # 兼容旧引用
        "tpot_mean": _mean(tpot),
        "decode_tps": _mean(rates),
        "wall_clock": wall,
    }


def _decode_response_messages(raw: Any) -> list[Any]:
    """解码 evalscope 的 response_messages 列。

    该列是 base64(pickle(list))，直接按文本匹配状态码会失效
    （曾导致 429 全部被误归为"其他"）。解码失败时返回空列表。
    """
    if raw is None:
        return []
    if isinstance(raw, list):
        return raw
    if not isinstance(raw, str):
        return []
    for fn in (lambda: pickle.loads(base64.b64decode(raw)),
               lambda: json.loads(raw)):
        try:
            val = fn()
            return val if isinstance(val, list) else [val]
        except Exception:
            continue
    return []


# 状态码 → 原因分类。2xx 不算失败原因：外层 HTTP 200 后流里仍可能写入限流。
_STATUS_LABELS = {
    429: "限流",
    408: "超时", 504: "超时", 502: "服务端错误",
    503: "服务端错误", 500: "服务端错误", 501: "服务端错误",
}
# 限流短语先于连接/超时匹配。裸 "connection" 会命中正文，只认传输层报错。
_RATE_LIMIT_PHRASES = (
    "requestbursttoofast", "bursttoofast", "burst too fast",
    "too many requests", "rate limit", "ratelimit",
)
_TEXT_LABELS = (
    ("timeout", "超时"), ("timed out", "超时"),
    ("connection reset", "连接失败"), ("connection refused", "连接失败"),
    ("connection aborted", "连接失败"), ("connection error", "连接失败"),
    ("connection closed", "连接失败"), ("connect timeout", "连接失败"),
    ("connectionerror", "连接失败"), ("broken pipe", "连接失败"),
    ("internal server error", "服务端错误"),
    ("bad gateway", "服务端错误"), ("service unavailable", "服务端错误"),
)
_STATUS_FIELDS = ("status_code", "http_status", "status", "code")
_ERROR_CODE_RE = re.compile(
    r"""["'](?:code|status|status_code|http_status)["']\s*:\s*["']?(4\d\d|5\d\d)\b""",
    re.I,
)


def _as_http_status(value: Any) -> int | None:
    """把 429 / "429" 收成 HTTP 状态码。RequestBurstTooFast 这类字符串不是状态码。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if 100 <= value < 600 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            number = int(text)
            return number if 100 <= number < 600 else None
    return None


def _walk_dicts(obj: Any):
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            yield from _walk_dicts(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _walk_dicts(value)


def _statuses_in(obj: Any) -> list[int]:
    found: list[int] = []
    for node in _walk_dicts(obj):
        for key in _STATUS_FIELDS:
            number = _as_http_status(node.get(key))
            if number is not None and number not in found:
                found.append(number)
    return found


def _pick_status(statuses: list[int]) -> int | None:
    """4xx/5xx 优先于外层 200，避免流里的 429 被响应头盖住。"""
    for number in statuses:
        if number >= 400:
            return number
    return statuses[0] if statuses else None


def extract_http_status(row: dict | None, msgs: Any = None, error_text: str = "") -> str:
    """从状态列、每一条消息和错误 JSON 里取 HTTP 状态码。"""
    statuses: list[int] = []
    if isinstance(row, dict):
        for key in ("status_code", "http_status"):
            number = _as_http_status(row.get(key))
            if number is not None and number not in statuses:
                statuses.append(number)
        if not error_text:
            error_text = str(row.get("error") or "")
    statuses.extend(n for n in _statuses_in(msgs) if n not in statuses)
    if error_text:
        parsed = None
        stripped = error_text.strip()
        if stripped[:1] in "[{":
            try:
                parsed = json.loads(stripped)
            except (json.JSONDecodeError, ValueError):
                parsed = None
        statuses.extend(n for n in _statuses_in(parsed) if n not in statuses)
        for match in _ERROR_CODE_RE.finditer(error_text):
            number = int(match.group(1))
            if number not in statuses:
                statuses.append(number)
    picked = _pick_status(statuses)
    return str(picked) if picked is not None else ""


def _error_frame_text(msgs: Any, error_text: str = "") -> str:
    """取出限流/错误帧。正常的 reasoning chunk 不算。"""
    parts: list[str] = []

    def add(text: str) -> None:
        cleaned = " ".join(str(text).split())
        if cleaned and cleaned not in parts:
            parts.append(cleaned)

    if error_text.strip():
        add(error_text)
    for node in _walk_dicts(msgs):
        err = node.get("error")
        if isinstance(err, str) and err.strip():
            add(err)
        elif isinstance(err, (dict, list)):
            add(json.dumps(err, ensure_ascii=False, default=str))
        code = node.get("code")
        if isinstance(code, str) and _as_http_status(code) is None and re.search(r"[A-Za-z]", code):
            if any(code.lower() in part.lower() for part in parts):
                continue
            message = node.get("message") or node.get("msg") or ""
            add(f"{code} {message}".strip())
    blob = json.dumps(msgs, ensure_ascii=False, default=str) if msgs else ""
    haystack = f"{error_text}\n{blob}".lower()
    if "requestbursttoofast" in haystack and not any("requestbursttoofast" in p.lower() for p in parts):
        add("RequestBurstTooFast")
    return " | ".join(parts)


def _is_rate_limited(status: int | None, focused: str, blob: str) -> bool:
    if status == 429:
        return True
    focused_low = focused.lower()
    blob_low = blob.lower()
    if any(phrase in blob_low for phrase in _RATE_LIMIT_PHRASES):
        return True
    # "too fast" 只在错误帧里认，避免推理正文里的同词被标成限流。
    if "too fast" in focused_low:
        return True
    return bool(re.search(r"\b429\b", focused_low))


def failure_label(row: dict) -> str:
    """单条失败的错误类型。限流优先于外层 200 和含糊的 connection。"""
    msgs = _decode_response_messages(row.get("response_messages"))
    error_text = str(row.get("error") or "")
    status_text = extract_http_status(row, msgs, error_text)
    status = int(status_text) if status_text.isdigit() else None
    focused = _error_frame_text(msgs, error_text)
    blob = json.dumps(msgs, ensure_ascii=False, default=str) if msgs else ""
    if _is_rate_limited(status, focused, f"{error_text}\n{blob}"):
        return "限流"
    if status in _STATUS_LABELS:
        return _STATUS_LABELS[status]
    if status is not None and 400 <= status < 500:
        return "客户端错误(4xx)"
    if status is not None and 500 <= status < 600:
        return "服务端错误"
    for source in (focused, blob):
        low = source.lower()
        for key, label in _TEXT_LABELS:
            if key in low:
                return label
    return "其他"


def failure_reasons(rows: list[dict]) -> Counter:
    """聚合失败原因：先认限流和状态码，再按错误文本兜底。"""
    cnt: Counter = Counter()
    for row in rows:
        if int(row.get("success") or 0) == 1:
            continue
        cnt[failure_label(row)] += 1
    return cnt


def _fmt(v: Any, prec: int = 2, dash: str = '-') -> str:
    if v is None:
        return dash
    try:
        return f"{float(v):.{prec}f}"
    except (TypeError, ValueError):
        return str(v)


def render(dbs: list[tuple[str, str, int, int, str]], title: str,
           model_hint: str = "", admission_model: str = "") -> str:
    groups = defaultdict(list)
    vendors = set()
    fail_items: list[dict] = []
    for db, bucket, parallel, number, vendor in dbs:
        rows = load_rows(db)
        if not rows:
            continue
        st = compute_stats(rows)
        st.update({"bucket": bucket, "parallel": parallel,
                   "number": number, "vendor": vendor})
        st["_failure_reasons"] = failure_reasons(rows)
        groups[bucket].append(st)
        vendors.add(vendor)
        # 收集失败请求明细（逐条，第四章用）
        for r in rows:
            if int(r.get("success") or 0) == 1:
                continue
            fail_items.append(
                _failed_detail(r, bucket, parallel, len(fail_items) + 1))

    vendor_label = " / ".join(sorted(vendors)) if vendors else "-"
    all_stats = [s for lst in groups.values() for s in lst]
    overall_total = sum(s["total"] for s in all_stats)
    overall_fail = sum(s["failed"] for s in all_stats)
    overall_rate = (1 - overall_fail / overall_total) if overall_total else 0.0

    # SLA 判定与 Excel 共用：成功率不到 100% 标红；准入模型另看分桶 TPS/TTFT
    def _sla_of(st: dict) -> dict:
        return evaluate_report_row(
            avg_prompt_tokens=st.get("prompt_tokens_mean"),
            success_rate_f=st.get("success_rate"),
            avg_ttft_s=st.get("ttft_mean"),
            p90_ttft_s=st.get("ttft_p90"),
            avg_rate_tps=st.get("rate_mean"),
            model=admission_model or model_hint,
            bucket=st.get("bucket"),
            p50_ttft_s=st.get("ttft_p50"),
            p95_ttft_s=st.get("ttft_p95"),
            p50_rate_tps=st.get("rate_p50"),
            p5_rate_tps=st.get("rate_p5"),
            cache_hit_ratio=st.get("cache_hit_ratio"),
        )

    sla_map = {id(s): _sla_of(s) for s in all_stats}
    bad_stats = [s for s in all_stats if not sla_map[id(s)]["pass"]]
    admission_active = any(
        sla_map[id(s)].get("mode") == "admission" and sla_map[id(s)].get("thresholds")
        for s in all_stats
    )
    ratio_pct = _sla_eval.ADMISSION_RATIO * 100
    ratio_bar = ""
    if admission_active:
        ratio_opt = f"{ratio_pct:g}"
        options = [("60", "60%"), ("90", "90%")]
        if ratio_opt not in ("60", "90"):
            options.append((ratio_opt, f"{ratio_opt}%"))
        options.append(("custom", "自定义"))

        def _opt(val: str, label: str) -> str:
            return (f'<option value="{val}"'
                    + (' selected' if ratio_opt == val else '') + f'>{label}</option>')

        ratio_bar = (
            '<div class="ratio-bar" id="ratio-bar">'
            '<label>准入比例 <select id="ratio-preset" autocomplete="off">'
            + "".join(_opt(v, label) for v, label in options)
            + '</select></label>'
            '<span id="ratio-custom-wrap" hidden>'
            '<input id="ratio-custom" type="number" min="0.1" max="100" step="any"'
            f' value="{ratio_opt}" autocomplete="off"> %</span>'
            '<span class="ratio-cur">当前准入线 = 基准 × '
            f'<b id="ratio-text">{admission_ratio_text()}</b></span>'
            '</div>')
    row_ids = {id(s): f"r{i}" for i, s in enumerate(all_stats)}
    _bad_cols = {
        FIELD_SUCCESS: 4,
        FIELD_AVG_TTFT: 5,
        FIELD_P50_TTFT: 8,
        FIELD_P90_TTFT: 9,
        FIELD_P95_TTFT: 10,
        FIELD_AVG_RATE: 17,
        FIELD_P5_RATE: 18,
        FIELD_P50_RATE: 19,
        FIELD_CACHE_HIT: 32,
    }
    _col_fields = {idx: field for field, idx in _bad_cols.items()}

    P = []  # noqa: N806  # 流水线补丁在 return 前注入 P.insert(0, ...)
    P.append(f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title><style>
*{{margin:0;padding:0;box-sizing:border-box}}
body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",
"Microsoft YaHei",sans-serif;background:#f8fafc;color:#0f172a;font-size:14px;
line-height:1.6;padding:24px 32px 80px}}
h1{{font-size:24px;margin:0 0 6px}}
h2{{font-size:18px;margin:30px 0 12px;padding-bottom:6px;border-bottom:2px solid #e2e8f0}}
h3{{font-size:15px;margin:16px 0 8px;color:#334155}}
.meta{{color:#64748b;font-size:13px;margin-bottom:14px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(168px,1fr));gap:12px;margin:14px 0}}
.card{{background:#fff;border:1px solid #e2e8f0;border-radius:8px;padding:14px 16px}}
.card .lbl{{color:#64748b;font-size:12px}}
.card .val{{font-size:21px;font-weight:600;margin-top:4px}}
.card.ok .val{{color:#16a34a}}
.card.warn .val{{color:#dc2626}}
.card.info .val{{color:#2563eb}}
.table-wrap{{overflow-x:auto;margin:8px 0 22px}}
.table-wrap table{{margin:0;min-width:100%}}
table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e2e8f0;
border-radius:8px;overflow:hidden;margin:8px 0 22px;font-size:13px}}
thead th{{background:#f1f5f9;font-weight:600;padding:10px 11px;text-align:right;
border-bottom:1px solid #e2e8f0;white-space:nowrap}}
thead th:first-child{{text-align:left}}
tbody td{{padding:9px 11px;border-bottom:1px solid #f1f5f9;text-align:right;
font-variant-numeric:tabular-nums;white-space:nowrap}}
tbody td:first-child{{text-align:left;font-weight:600}}
tbody tr:hover td{{background:#f8fafc}}
.bad{{color:#dc2626;font-weight:600}}
.good{{color:#16a34a;font-weight:600}}
.row-bad td{{background:#fff1f2}}
tr.row-bad:hover td{{background:#ffe4e6}}
.cell-bad{{color:#b91c1c;font-weight:700}}
.sla-hint{{color:#b91c1c;font-size:12px;margin:0 0 6px}}
.ratio-bar{{display:flex;align-items:center;gap:10px;flex-wrap:wrap;background:#fff;
border:1px solid #e2e8f0;border-radius:8px;padding:10px 14px;margin:12px 0 18px;font-size:13px}}
.ratio-bar select,.ratio-bar input{{font:inherit;padding:3px 6px;border:1px solid #cbd5e1;
border-radius:6px;background:#fff;color:#0f172a}}
.ratio-bar input{{width:76px}}
.ratio-bar .ratio-cur{{color:#64748b}}
[hidden]{{display:none !important}}
.note{{background:#fff;border-left:4px solid #2563eb;border-radius:0 8px 8px 0;
padding:12px 16px;margin:12px 0 20px}}
.note ul{{margin:6px 0 0 18px}}
.note li{{margin:4px 0}}
.bar{{display:flex;align-items:center;gap:10px;margin:6px 0}}
.bar .n{{width:110px;flex:none;font-size:12px;color:#334155}}
.bar .t{{flex:1;background:#f1f5f9;border-radius:4px;height:16px;overflow:hidden}}
.bar .f{{height:100%;border-radius:4px;background:#dc2626}}
.bar .v{{width:80px;flex:none;text-align:right;font-size:12px;color:#475569}}
.footer{{color:#94a3b8;font-size:12px;margin-top:44px;padding-top:16px;
border-top:1px solid #e2e8f0;text-align:center}}
.fail-table td{{white-space:normal;vertical-align:top}}
.fail-table td.summary{{max-width:460px;word-break:break-all}}
.fail-table details summary{{cursor:pointer;color:#2563eb;font-size:12px;user-select:none}}
.fail-table .k{{color:#64748b;font-size:11px;font-weight:600;margin-top:8px}}
.fail-table pre{{margin:4px 0 0;padding:8px 10px;background:#f8fafc;border:1px solid #e2e8f0;
border-radius:6px;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;
white-space:pre-wrap;word-break:break-word;max-height:240px;overflow:auto}}
</style></head><body>
<h1>{title}</h1>
<p class="meta">供应商 <strong>{vendor_label}</strong>""" + (
    f" ｜ 模型 <strong>{model_hint}</strong>" if model_hint else "") +
    f""" ｜ 档位 {len(groups)} 个 ｜ 并发档 {len(all_stats)} 组</p>
{ratio_bar}

<h2>一、总体结论</h2>
<div class="grid">
  <div class="card info"><div class="lbl">总请求数</div><div class="val">{overall_total}</div></div>
  <div class="card ok"><div class="lbl">成功</div><div class="val">{overall_total - overall_fail}</div></div>
  <div class="card warn"><div class="lbl">失败</div><div class="val">{overall_fail}</div></div>
  <div class="card {'ok' if overall_rate + 1e-9 >= 1.0 else 'warn'}"><div class="lbl">总成功率</div>
    <div class="val">{overall_rate:.1%}</div></div>
  <div class="card {'ok' if not bad_stats else 'warn'}" id="sla-card"><div class="lbl">SLA 不达标</div>
    <div class="val" id="sla-count">{len(bad_stats)} / {len(all_stats)}</div></div>
</div>
<div class="note">{overall_note(all_stats, overall_rate, overall_fail)}</div>
""")

    # SLA 不达标明细（与表格标红同源，给结论层一个可直接引用的清单）
    from html import escape as _esc
    shown = bad_stats[:30]
    items = "".join(
        f"<li>档位 <strong>{_esc(str(s['bucket']))}</strong> 并发 "
        f"<strong>{s['parallel']}</strong>"
        + (f"（{_esc(str(s['vendor']))}）" if s.get("vendor") else "")
        + "："
        f"{_esc('；'.join(sla_map[id(s)]['violations']))}</li>"
        for s in shown
    )
    more = (f"<li>另有 {len(bad_stats) - len(shown)} 项未列出，详见上表标红行。</li>"
            if len(bad_stats) > len(shown) else "")
    P.append('<div class="note" id="sla-fail-wrap" style="border-left-color:#dc2626;'
             + ('' if bad_stats else 'display:none;')
             + f'"><b>⚠ SLA 不达标（<span id="sla-fail-n">{len(bad_stats)}</span> 项）</b>'
             + f'<ul id="sla-fail-list">{items}{more}</ul></div>')

    # ── 二、并发梯度矩阵（每个 bucket 一张表；指标与 xlsx 性能指标 sheet 完全同口径）──
    P.append("<h2>二、并发梯度对比</h2>")
    for bucket in sorted(groups, key=bucket_tokens):
        stats = sorted(groups[bucket], key=lambda s: s["parallel"])
        P.append(f"<h3>档位 {bucket}</h3>")
        _sample = sla_map.get(id(stats[0])) if stats else None
        if _sample and _sample.get("mode") == "admission" and _sample.get("thresholds"):
            _b = _sample["thresholds"]
            P.append(
                f'<div class="sla-hint" data-band-label="{_esc(str(_b["band_label"]))}"'
                f' data-tps-p50="{_b["tps_p50"]!r}" data-tps-p5="{_b["tps_p5"]!r}"'
                f' data-ttft-p50="{_b["ttft_p50"]!r}" data-ttft-p95="{_b["ttft_p95"]!r}">'
                f'准入基准（{_b["band_label"]}）：'
                f'TPS P50 {_b["tps_p50"]:.2f} ｜ TPS P5 {_b["tps_p5"]:.2f} ｜ '
                f'TTFT P50 {_b["ttft_p50"]:.2f}s ｜ TTFT P95 {_b["ttft_p95"]:.2f}s'
                f'（准入线 = 基准 × {admission_ratio_text()}；成功率须 100%；'
                f'KV 命中不参与标红；不达标行标红，未达标单元格加粗）</div>')
        P.append('<div class="table-wrap"><table><thead><tr>'
                 '<th>并发</th><th>总请求</th><th>成功</th><th>失败</th><th>成功率</th>'
                 '<th>Avg TTFT(s)</th><th>Min TTFT(s)</th><th>Max TTFT(s)</th>'
                 '<th>P50 TTFT(s)</th><th>P90 TTFT(s)</th><th>P95 TTFT(s)</th><th>P99 TTFT(s)</th>'
                 '<th>Avg TTLT(s)</th><th>P50 TTLT(s)</th><th>P90 TTLT(s)</th><th>P95 TTLT(s)</th><th>P99 TTLT(s)</th>'
                 '<th>Avg Rate(t/s)</th><th>P5 Rate(t/s)</th><th>P50 Rate(t/s)</th>'
                 '<th>P90 Rate(t/s)</th><th>P95 Rate(t/s)</th><th>P99 Rate(t/s)</th>'
                 '<th>Avg ITL(s)</th><th>P50 ITL(s)</th><th>P90 ITL(s)</th><th>P95 ITL(s)</th><th>P99 ITL(s)</th>'
                 '<th>Avg Prompt Tokens</th><th>Avg Completion Tokens</th><th>Total Tokens</th>'
                 '<th>Avg Cached Tokens</th><th>Avg Cache Hit Ratio</th><th>Avg Total Time(ms)</th>'
                 '<th>Output TPM</th><th>Output TPS</th><th>Input TPM</th><th>TPM</th>'
                 '</tr></thead><tbody>')
        for s in stats:
            sla = sla_map[id(s)]
            rate = s["success_rate"]
            cls = "good" if rate + 1e-9 >= 1.0 else "bad"
            cells = [
                str(s["parallel"]), str(s["total"]), str(s["success"]), str(s["failed"]),
                f'<span class="{cls}">{rate:.2%}</span>',
                # 秒/速率类 3 位小数，与 xlsx "0.000" 格式一致
                _fmt(s["ttft_mean"], 3), _fmt(s["ttft_min"], 3), _fmt(s["ttft_max"], 3),
                _fmt(s["ttft_p50"], 3), _fmt(s["ttft_p90"], 3), _fmt(s["ttft_p95"], 3), _fmt(s["ttft_p99"], 3),
                _fmt(s["latency_mean"], 3), _fmt(s["latency_p50"], 3), _fmt(s["latency_p90"], 3),
                _fmt(s["latency_p95"], 3), _fmt(s["latency_p99"], 3),
                _fmt(s["rate_mean"], 3), _fmt(s["rate_p5"], 3), _fmt(s["rate_p50"], 3),
                _fmt(s["rate_p90"], 3), _fmt(s["rate_p95"], 3), _fmt(s["rate_p99"], 3),
                _fmt(s["itl_mean"], 3), _fmt(s["itl_p50"], 3), _fmt(s["itl_p90"], 3),
                _fmt(s["itl_p95"], 3), _fmt(s["itl_p99"], 3),
                _fmt(s["prompt_tokens_mean"], 1), _fmt(s["completion_tokens_mean"], 1),
                f"{s['total_tokens']:,}",
                _fmt(s["cached_tokens_mean"], 1),
                (f"{s['cache_hit_ratio']:.1%}" if s["cache_hit_ratio"] is not None else "-"),
                _fmt(s["avg_total_ms"]),
                _fmt(s["output_tpm"]), _fmt(s["output_tps"]),
                _fmt(s["input_tpm"]), _fmt(s["tpm"]),
            ]
            # 超标单元格标红（列序与上面的 cells 一一对应）
            tds = []
            for _idx, _c in enumerate(cells):
                _field = _col_fields.get(_idx)
                if _field:
                    _bad = " cell-bad" if _field in sla["failed_fields"] else ""
                    tds.append(
                        f'<td><span class="cv{_bad}" data-field="{_FIELD_KEYS[_field]}">'
                        f'{_c}</span></td>')
                else:
                    tds.append(f"<td>{_c}</td>")
            row_cls = ' class="row-bad"' if not sla["pass"] else ""
            P.append(f'<tr data-row-id="{row_ids[id(s)]}"{row_cls}>'
                     + "".join(tds) + "</tr>")
        P.append("</tbody></table></div>")

    # ── 三、失败分析 ──
    P.append("<h2>三、失败分析</h2>")
    agg: Counter = Counter()
    for s in all_stats:
        agg.update(s.get("_failure_reasons") or {})
    if agg:
        total_fail = sum(agg.values()) or 1
        P.append('<div class="card" style="margin-bottom:18px">')
        for reason, cnt in agg.most_common():
            pct = cnt / total_fail * 100
            P.append(
                f'<div class="bar"><div class="n">{reason}</div>'
                f'<div class="t"><div class="f" style="width:{pct:.1f}%"></div></div>'
                f'<div class="v">{cnt} ({pct:.0f}%)</div></div>'
            )
        P.append("</div>")
        P.append(failure_advice(agg))
    else:
        P.append('<p class="meta">✅ 本次压测无失败请求。</p>')

    # ── 四、失败请求明细（逐条，仅在有失败时输出）──
    if fail_items:
        P.append(render_failure_details(fail_items))

    if admission_active:
        payload = {
            "ratio": _sla_eval.ADMISSION_RATIO,
            "rows": [
                {
                    "id": row_ids[id(s)],
                    "mode": sla_map[id(s)].get("mode") or "",
                    "bucket": s["bucket"],
                    "parallel": s["parallel"],
                    "vendor": s.get("vendor", ""),
                    "successRate": _finite_or_none(s.get("success_rate")),
                    "p50Rate": _finite_or_none(s.get("rate_p50")),
                    "p5Rate": _finite_or_none(s.get("rate_p5")),
                    "p50Ttft": _finite_or_none(s.get("ttft_p50")),
                    "p95Ttft": _finite_or_none(s.get("ttft_p95")),
                    "thresholds": sla_map[id(s)].get("thresholds"),
                    "basePass": bool(sla_map[id(s)].get("pass")),
                    "baseViolations": list(sla_map[id(s)].get("violations") or []),
                    "baseFailed": [_FIELD_KEYS.get(f, f)
                                   for f in sorted(sla_map[id(s)].get("failed_fields") or [])],
                }
                for s in all_stats
            ],
        }
        P.append(render_ratio_script(payload))

    P.append('<div class="footer">由 THVV · TokenHub Vendor Verifier 生成</div>')
    P.append("</body></html>")
    return "\n".join(P)


def overall_note(all_stats: list[dict], rate: float, fail: int) -> str:
    items = ["<ul>"]
    if fail == 0:
        items.append("<li>✅ 全部请求成功，无失败项。</li>")
    else:
        items.append(f"<li>⚠️ 共 <strong>{fail}</strong> 条请求失败，"
                     f"总成功率 <strong>{rate:.1%}</strong>。</li>")
    if all_stats:
        best = max(all_stats, key=lambda s: s["success_rate"])
        worst = min(all_stats, key=lambda s: s["success_rate"])
        items.append(
            f"<li>成功率最高：并发 <strong>{best['parallel']}</strong>"
            f"（{best['bucket']}，{best['success_rate']:.1%}）；"
            f"最低：并发 <strong>{worst['parallel']}</strong>"
            f"（{worst['bucket']}，{worst['success_rate']:.1%}）。</li>")
        fastest = min([s for s in all_stats if s["ttft_mean"]],
                      key=lambda s: s["ttft_mean"], default=None)
        if fastest:
            items.append(f"<li>首字节延迟最优：并发 "
                         f"<strong>{fastest['parallel']}</strong>，TTFT "
                         f"<strong>{fastest['ttft_mean']:.2f}s</strong>。</li>")
    items.append("</ul>")
    return "\n".join(items)


def failure_advice(agg: Counter) -> str:
    """按失败原因给出可操作建议。"""
    tips = {
        "限流": "降低并发或请求速率后重跑；若为账户额度限制，需联系供应商提额。",
        "超时": "确认 read-timeout 是否足够（当前 perf 默认 600s）；"
                "若端点本身慢，需供应商优化或降低 max_tokens。",
        "连接失败": "检查端点连通性与网络链路。",
        "服务端错误": "5xx 属供应商侧问题，需供应商排查；注意压测工具不会自动重试。",
    }
    out = ['<div class="note"><strong>处置建议</strong><ul>']
    for reason, _cnt in agg.most_common():
        tip = tips.get(reason)
        if tip:
            out.append(f"<li><strong>{reason}</strong>：{tip}</li>")
    if len(out) == 1:
        out.append("<li>其他类型失败：请查看报告中「失败请求明细」逐条排查。</li>")
    out.append("</ul></div>")
    return "\n".join(out)


# 失败请求 Body 截断长度（报告为单文件 HTML，避免体积失控）
_FAIL_BODY_CHARS = 2000
# 供应商请求 id：显式 request_id，或 OpenAI 兼容流式 chunk 的 completion id。
_REQUEST_ID_KEYS = (
    "request_id", "requestId", "x-request-id", "x_request_id",
    "X-Request-Id", "Request-Id",
)
_HEADER_ID_KEYS = {"x-request-id", "x-requestid", "request-id", "x-dashscope-request-id"}
_ID_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:-]{6,128}$")
_COMPLETION_ID_RE = re.compile(r"^(?:chat)?cmpl-[A-Za-z0-9_-]{8,}$")
_REQUEST_ID_TEXT_RE = re.compile(
    r"""(?:request[_ ]?id|x-request-id)["'\s:=]+["']?([A-Za-z0-9_.:-]{6,128})""",
    re.I,
)
_COMPLETION_TEXT_RE = re.compile(r"\b((?:chat)?cmpl-[A-Za-z0-9_-]{8,})\b")


def _take_request_id(obj: Any, found: list[str]) -> None:
    """只看这一层和 error / headers，不进模型输出，避免把正文里的 id 当成请求号。"""
    if not isinstance(obj, dict):
        return
    for key in _REQUEST_ID_KEYS:
        val = obj.get(key)
        if isinstance(val, str) and _ID_TOKEN_RE.match(val.strip()) and val.strip() not in found:
            found.append(val.strip())
    headers = obj.get("headers") or obj.get("response_headers")
    if isinstance(headers, dict):
        for key, val in headers.items():
            if str(key).lower() in _HEADER_ID_KEYS and isinstance(val, str):
                token = val.strip()
                if _ID_TOKEN_RE.match(token) and token not in found:
                    found.append(token)
    err = obj.get("error")
    if isinstance(err, dict):
        _take_request_id(err, found)
    elif isinstance(err, str):
        for match in _REQUEST_ID_TEXT_RE.finditer(err):
            token = match.group(1)
            if token not in found:
                found.append(token)


def _vendor_request_id(msgs: Any, error_text: str = "") -> str:
    """失败响应里的供应商请求 id。有 request_id 用 request_id，否则用 completion id。"""
    request_ids: list[str] = []
    completion_ids: list[str] = []
    items = msgs if isinstance(msgs, list) else ([msgs] if isinstance(msgs, dict) else [])
    for msg in items[:8]:
        if isinstance(msg, str):
            for match in _REQUEST_ID_TEXT_RE.finditer(msg):
                token = match.group(1)
                if token not in request_ids:
                    request_ids.append(token)
            if not completion_ids:
                match = _COMPLETION_TEXT_RE.search(msg)
                if match:
                    completion_ids.append(match.group(1))
            continue
        if not isinstance(msg, dict):
            continue
        _take_request_id(msg, request_ids)
        obj = str(msg.get("object") or "")
        raw_id = msg.get("id")
        if isinstance(raw_id, str):
            token = raw_id.strip()
            if token and token not in completion_ids and (
                "completion" in obj or _COMPLETION_ID_RE.match(token)
            ) and _ID_TOKEN_RE.match(token):
                completion_ids.append(token)
    if not request_ids and not completion_ids and error_text:
        text = error_text.strip()
        parsed = None
        if text[:1] in "[{":
            try:
                parsed = json.loads(text)
            except (json.JSONDecodeError, ValueError):
                parsed = None
        if isinstance(parsed, (dict, list)):
            return _vendor_request_id(parsed if isinstance(parsed, list) else [parsed], "")
        for match in _REQUEST_ID_TEXT_RE.finditer(text):
            token = match.group(1)
            if token not in request_ids:
                request_ids.append(token)
        match = _COMPLETION_TEXT_RE.search(text)
        if match:
            completion_ids.append(match.group(1))
    if request_ids:
        return request_ids[0]
    return completion_ids[0] if completion_ids else ""


def _failed_detail(row: dict, bucket: str, parallel: int, no: int) -> dict:
    """提取单条失败请求的明细，含供应商侧请求 id。

    详细说明优先写错误帧（如 RequestBurstTooFast），不写开头的 reasoning。
    响应正文被截断时仍保留这段错误帧。
    """
    msgs = _decode_response_messages(row.get("response_messages"))
    error_text = str(row.get("error") or "")
    status = extract_http_status(row, msgs, error_text)

    body = error_text
    if not body and msgs:
        try:
            body = json.dumps(msgs, ensure_ascii=False, default=str)
        except Exception:
            body = str(msgs)

    excerpt = _error_frame_text(msgs, error_text)
    summary_src = excerpt or body
    summary = " ".join(summary_src.split())[:300]
    response = body
    if len(body) > _FAIL_BODY_CHARS:
        response = body[:_FAIL_BODY_CHARS]
        if excerpt and excerpt not in response:
            response += "\n…[截断处之后的错误帧]\n" + excerpt[:_FAIL_BODY_CHARS]
    return {
        "no": no,
        "bucket": bucket,
        "parallel": parallel,
        "status": status,
        "request_id": _vendor_request_id(msgs, error_text),
        "summary": summary,
        "request": str(row.get("request") or "")[:_FAIL_BODY_CHARS],
        "response": response,
        "ttft": row.get("first_chunk_latency"),
        "latency": row.get("latency"),
    }


def render_failure_details(items: list[dict]) -> str:
    """逐条罗列所有失败请求；点击行内 details 展开完整请求 / 响应 Body。"""
    from html import escape
    out = [
        '<h2>四、失败请求明细</h2>',
        f'<p class="meta">共 <strong>{len(items)}</strong> 条失败请求，逐条罗列；'
        '点击「详情」展开完整请求 / 响应 Body（超长截断，原始数据见 benchmark_data.db）。</p>',
        '<table class="fail-table"><thead><tr>'
        '<th>#</th><th>档位</th><th>并发</th><th>HTTP状态码</th>'
        '<th>请求 ID</th><th>错误摘要</th><th>TTLT(s)</th><th>详情</th>'
        '</tr></thead><tbody>',
    ]
    for it in items:
        out.append(
            f'<tr><td>{it["no"]}</td>'
            f'<td>{escape(str(it["bucket"]))}</td>'
            f'<td>{it["parallel"]}</td>'
            f'<td>{escape(it["status"])}</td>'
            f'<td>{escape(it.get("request_id") or "-")}</td>'
            f'<td class="summary">{escape(it["summary"])}</td>'
            f'<td>{_fmt(it["latency"])}</td>'
            f'<td><details><summary>详情</summary><div>'
            f'<div class="k">请求 Body</div><pre>{escape(it["request"])}</pre>'
            f'<div class="k">响应 Body</div><pre>{escape(it["response"])}</pre>'
            f'<div class="k">TTFT {_fmt(it["ttft"])}s ｜ TTLT {_fmt(it["latency"])}s</div>'
            f'</div></details></td></tr>'
        )
    out.append('</tbody></table>')
    return "\n".join(out)


def _finite_or_none(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


_RATIO_SCRIPT_JS = r"""
(function () {
  var dataEl = document.getElementById('sla-data');
  if (!dataEl) return;
  var DATA;
  try { DATA = JSON.parse(dataEl.textContent); } catch (e) { return; }

  function esc(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
    });
  }
  function pctText(p) {
    var v = Math.round(p * 1e6) / 1e6;
    return String(v) + '%';
  }
  function fmt2(v) { return Number(v).toFixed(2); }

  function checkHigh(meas, base, key, label, unit, b, violations, failed, ratio, rtext) {
    if (meas === null || meas === undefined || base === null || base === undefined || base <= 0) {
      violations.push(label + ' 缺失（档位 ' + b.band_label + '）');
      failed[key] = true;
      return;
    }
    var r = meas / base;
    if (r + 1e-12 < ratio) {
      violations.push(label + ' ' + fmt2(meas) + unit + ' / 基准 ' + fmt2(base) + unit +
        ' = ' + fmt2(r * 100) + '% < ' + rtext + '（' + b.band_label + '）');
      failed[key] = true;
    }
  }
  function checkLow(meas, base, key, label, b, violations, failed, ratio, rtext) {
    if (meas === null || meas === undefined || base === null || base === undefined) {
      violations.push(label + ' 缺失（档位 ' + b.band_label + '）');
      failed[key] = true;
      return;
    }
    if (meas <= 0) return;
    var r = base / meas;
    if (r + 1e-12 < ratio) {
      violations.push(label + ' 基准 ' + fmt2(base) + 's / 实测 ' + fmt2(meas) + 's = ' +
        fmt2(r * 100) + '% < ' + rtext + '（' + b.band_label + '）');
      failed[key] = true;
    }
  }

  function evalRow(row, ratio, rtext) {
    if (row.mode !== 'admission' || !row.thresholds) {
      var baseFailed = {};
      (row.baseFailed || []).forEach(function (f) { baseFailed[f] = true; });
      return {pass: !!row.basePass, failed: baseFailed, violations: (row.baseViolations || []).slice()};
    }
    var b = row.thresholds;
    var violations = [];
    var failed = {};
    checkHigh(row.p50Rate, b.tps_p50, 'p50_rate', 'P50 Rate', ' t/s', b, violations, failed, ratio, rtext);
    checkHigh(row.p5Rate, b.tps_p5, 'p5_rate', 'P5 Rate', ' t/s', b, violations, failed, ratio, rtext);
    checkLow(row.p50Ttft, b.ttft_p50, 'p50_ttft', 'P50 TTFT', b, violations, failed, ratio, rtext);
    checkLow(row.p95Ttft, b.ttft_p95, 'p95_ttft', 'P95 TTFT', b, violations, failed, ratio, rtext);
    if (row.successRate !== null && row.successRate !== undefined && row.successRate + 1e-9 < 1.0) {
      violations.push('成功率 ' + fmt2(row.successRate * 100) + '% < 100%');
      failed.success = true;
    }
    var pass = true;
    for (var k in failed) { if (failed[k]) { pass = false; break; } }
    return {pass: pass, failed: failed, violations: violations};
  }

  function applyRatio(pct) {
    if (!isFinite(pct) || pct <= 0 || pct > 100) return;
    var ratio = pct / 100;
    var rtext = pctText(pct);
    var bad = [];
    DATA.rows.forEach(function (row) {
      var res = evalRow(row, ratio, rtext);
      var tr = document.querySelector('tr[data-row-id="' + row.id + '"]');
      if (tr) {
        tr.classList.toggle('row-bad', !res.pass);
        var cols = tr.querySelectorAll('.cv[data-field]');
        for (var i = 0; i < cols.length; i++) {
          var el = cols[i];
          el.classList.toggle('cell-bad', !!res.failed[el.getAttribute('data-field')]);
        }
      }
      if (!res.pass) bad.push({row: row, violations: res.violations});
    });

    var rtextEl = document.getElementById('ratio-text');
    if (rtextEl) rtextEl.textContent = rtext;

    var hints = document.querySelectorAll('.sla-hint[data-band-label]');
    for (var h = 0; h < hints.length; h++) {
      var elH = hints[h];
      var bl = elH.getAttribute('data-band-label');
      var a = fmt2(parseFloat(elH.getAttribute('data-tps-p50')));
      var b5 = fmt2(parseFloat(elH.getAttribute('data-tps-p5')));
      var t50 = fmt2(parseFloat(elH.getAttribute('data-ttft-p50')));
      var t95 = fmt2(parseFloat(elH.getAttribute('data-ttft-p95')));
      elH.textContent = '准入基准（' + bl + '）：TPS P50 ' + a + ' ｜ TPS P5 ' + b5 +
        ' ｜ TTFT P50 ' + t50 + 's ｜ TTFT P95 ' + t95 + 's（准入线 = 基准 × ' + rtext +
        '；成功率须 100%；KV 命中不参与标红；不达标行标红，未达标单元格加粗）';
    }

    var total = DATA.rows.length;
    var card = document.getElementById('sla-card');
    var cnt = document.getElementById('sla-count');
    if (cnt) cnt.textContent = bad.length + ' / ' + total;
    if (card) {
      card.classList.remove('ok', 'warn');
      card.classList.add(bad.length ? 'warn' : 'ok');
    }
    var wrap = document.getElementById('sla-fail-wrap');
    var list = document.getElementById('sla-fail-list');
    var num = document.getElementById('sla-fail-n');
    if (num) num.textContent = String(bad.length);
    if (wrap) wrap.style.display = bad.length ? '' : 'none';
    if (list) {
      var html = '';
      bad.slice(0, 30).forEach(function (x) {
        var r = x.row;
        html += '<li>档位 <strong>' + esc(r.bucket) + '</strong> 并发 <strong>' + r.parallel +
          '</strong>' + (r.vendor ? '（' + esc(r.vendor) + '）' : '') + '：' +
          esc(x.violations.join('；')) + '</li>';
      });
      if (bad.length > 30) html += '<li>另有 ' + (bad.length - 30) + ' 项未列出，详见上表标红行。</li>';
      list.innerHTML = html;
    }
  }

  var preset = document.getElementById('ratio-preset');
  var customWrap = document.getElementById('ratio-custom-wrap');
  var custom = document.getElementById('ratio-custom');
  function presetValueFor(pct) {
    if (!preset) return 'custom';
    for (var i = 0; i < preset.options.length; i++) {
      var v = preset.options[i].value;
      if (v !== 'custom' && Math.abs(parseFloat(v) - pct) < 1e-9) return v;
    }
    return 'custom';
  }
  function refresh() {
    if (!preset) return;
    var isCustom = preset.value === 'custom';
    if (customWrap) customWrap.hidden = !isCustom;
    var pct = isCustom ? parseFloat(custom ? custom.value : 'NaN') : parseFloat(preset.value);
    if (custom) custom.style.borderColor = (isCustom && !(isFinite(pct) && pct > 0 && pct <= 100)) ? '#dc2626' : '';
    applyRatio(pct);
  }
  if (preset) {
    var passedPct = Math.round(DATA.ratio * 100 * 1e6) / 1e6;
    preset.value = presetValueFor(passedPct);
    if (preset.value === 'custom' && custom) custom.value = String(passedPct);
    preset.addEventListener('change', function () {
      if (preset.value === 'custom' && custom && !custom.value) {
        custom.value = String(passedPct);
      }
      refresh();
    });
  }
  if (custom) custom.addEventListener('input', refresh);
  refresh();
})();
"""


def render_ratio_script(payload: dict) -> str:
    """把每行原始指标和准入基准嵌入 HTML，供页面顶部下拉/自定义比例实时重算标红。"""
    data_json = json.dumps(payload, ensure_ascii=False, allow_nan=False).replace("</", "<\\/")
    return ('<script id="sla-data" type="application/json">' + data_json + '</script>'
            '<script>' + _RATIO_SCRIPT_JS + '</script>')


def main():
    ap = argparse.ArgumentParser(description="生成性能压测仪表盘 HTML")
    ap.add_argument("--results-dir", default="results", help="结果根目录")
    ap.add_argument("--run-dir", default="", help="单个 run 目录（优先于 --results-dir）")
    ap.add_argument("--out", default="", help="输出 HTML 路径，默认 <root>/性能测试报告.html")
    ap.add_argument("--title", default="性能压测仪表盘")
    ap.add_argument("--model", default="", help="模型名（展示用）")
    ap.add_argument("--admission-model", default=os.environ.get("ADMISSION_MODEL", ""),
                    help="准入判定用的标准模型名（如 glm-5.3-flash）；默认取环境变量 "
                         "ADMISSION_MODEL，否则回退 --model")
    ap.add_argument("--admission-ratio", default=None,
                    help=f"分桶准入比例：0.6 / 60 / 60%% 均可（默认取环境变量 "
                         f"ADMISSION_RATIO，否则 {DEFAULT_ADMISSION_RATIO:g}）")
    args = ap.parse_args()

    if args.admission_ratio:
        try:
            set_admission_ratio(args.admission_ratio)
        except ValueError as exc:
            raise SystemExit(str(exc))
    sla_model = args.admission_model or args.model
    hit_key = admission_model_key(sla_model)
    print(f"[sla] 分桶准入比例 = {admission_ratio_text()}｜准入模型 = {sla_model or '-'}"
          f"｜命中准入表 = {hit_key or '否（仅判成功率）'}")

    root = args.run_dir or args.results_dir
    if not os.path.isdir(root):
        raise SystemExit(f"目录不存在: {root}")

    dbs = find_dbs(root)
    if not dbs:
        raise SystemExit(f"未在 {root} 下找到 benchmark_data.db")

    html = render(dbs, args.title, args.model, args.admission_model)
    out = args.out or os.path.join(root, "性能测试报告.html")
    with open(out, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"✅ 仪表盘已生成: {os.path.abspath(out)}")
    print(f"   扫描到 {len(dbs)} 个并发组，大小 {os.path.getsize(out)/1024:.1f} KB")


if __name__ == "__main__":
    main()
