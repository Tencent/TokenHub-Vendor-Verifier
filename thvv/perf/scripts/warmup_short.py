"""预热阶段只 prefill、不 decode：把预热请求的 max_tokens 临时压到 1。

为什么
------
evalscope 的 ``--warmup-num`` 只是把前 N 条请求标记为 warmup（不进统计、不落 db），
请求体仍沿用正式测量参数。于是预热的每条请求都会**完整生成一遍答案**：
实测 ``--max-tokens 4096`` 下模型输出 1500~2800 tokens，单条 11~16 秒，而 TTFT
只有 0.15~1.1 秒 —— 预热 8 条串行要白烧 1.5~2 分钟/测量点，p=1 阶梯尤其明显。

预热的目的只是让服务端把该前缀的 KV 缓存建好，不需要输出内容，所以这里在预热
phase 内把 ``args.max_tokens`` 临时设为 1（默认），phase 结束 ``finally`` 恢复，
正式测量完全不受影响（两者本来就是两个 phase，中间有屏障）。

注意
----
- 插件 ``build_request`` 里是 ``param = param or self.param``，而 ``self.param`` 就是
  同一个 ``Arguments`` 对象，所以改 ``args.max_tokens`` 立即对预热请求生效。
- 若数据集里单轮自带 ``max_tokens``（multi-turn 的 ``turn.max_tokens``），该值会覆盖
  全局参数，这类数据集的预热仍按它自己的值走。
- 开关：``WARMUP_MAX_TOKENS``（默认 1；设 0 关闭，沿用正式参数）。
"""
import os

ENV_NAME = 'WARMUP_MAX_TOKENS'
DEFAULT_MAX_TOKENS = 1


def _cap() -> int:
    """预热用的 max_tokens；<=0 表示不干预。"""
    raw = os.environ.get(ENV_NAME, '').strip()
    if not raw:
        return DEFAULT_MAX_TOKENS
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_MAX_TOKENS


def _install(cap: int) -> None:
    from evalscope.perf.core.strategies.closed_loop import ClosedLoopStrategy
    from evalscope.perf.core.strategies.multi_turn import MultiTurnStrategy

    for cls in (MultiTurnStrategy, ClosedLoopStrategy):
        if getattr(cls, '_thvv_warmup_short', False):
            continue
        orig = cls._run_phase

        async def _run_phase(self, *args, __orig=orig, **kwargs):
            # 两种签名：multi_turn(budget, is_warmup, deadline) / closed_loop(requests, is_warmup, deadline)
            is_warmup = kwargs.get('is_warmup')
            if is_warmup is None and len(args) >= 2:
                is_warmup = args[1]
            if not is_warmup:
                return await __orig(self, *args, **kwargs)

            args_obj = self.args
            old = args_obj.max_tokens
            try:
                try:
                    args_obj.max_tokens = cap
                except Exception:  # 赋值失败（如模型 frozen）就不干预，按原参数跑预热
                    return await __orig(self, *args, **kwargs)
                return await __orig(self, *args, **kwargs)
            finally:
                args_obj.max_tokens = old

        cls._run_phase = _run_phase
        cls._thvv_warmup_short = True

    print(
        f'[warmup-short] 预热阶段 max_tokens={cap}（只 prefill，正式测量不受影响；'
        f'{ENV_NAME}=0 可关）',
        flush=True,
    )


def install_if_enabled() -> bool:
    """按 WARMUP_MAX_TOKENS 决定是否安装 patch；任何异常都不影响跑测。"""
    cap = _cap()
    if cap <= 0:
        return False
    try:
        _install(cap)
    except Exception as exc:  # 补丁失败只降级，不让跑测挂掉
        print(f'[warmup-short] 安装失败，已跳过：{exc}', flush=True)
        return False
    return True
