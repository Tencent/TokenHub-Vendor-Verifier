"""Python 启动自动加载（sitecustomize）——兼容性补丁。

修复 evalscope 在 transformers >= 5.x 下的 token 计数错误：

transformers 5.x 的 ``apply_chat_template(tokenize=True)`` 返回值从旧的
``List[int]`` 变成了 ``BatchEncoding``（dict-like，含 input_ids / attention_mask
等键）。旧版 evalscope 的 ``tokenize_chat_messages`` 直接对其 ``len()``，得到的是
键数（2）而非 token 数，导致 ``check_prompt_length`` 把全部 prompt 过滤掉，最终
报 ``Dataset "custom_multi_turn" produced no conversations!``。

本模块在 evalscope 导入后，把 ``tokenize_chat_messages`` 替换为对返回值做归一化
的版本，始终返回平坦的 ``List[int]``。对未安装 evalscope 的环境静默跳过，无副作用。
"""
try:
    import evalscope.perf.plugin.datasets.utils as _u
except Exception:  # 无 evalscope 的环境，跳过
    pass
else:

    def _normalize(result):
        """把 apply_chat_template 的返回值归一化为平坦的 List[int]；无法识别返回 None。"""
        if isinstance(result, dict) and 'input_ids' in result:
            ids = result['input_ids']
        elif hasattr(result, 'input_ids'):
            ids = result.input_ids
        elif isinstance(result, list):
            ids = result
        else:
            return None
        # tensor -> list
        ids = ids.tolist() if hasattr(ids, 'tolist') else list(ids)
        # 去掉意外多出的 batch 维度：[[ids]] -> [ids]
        if ids and isinstance(ids[0], list):
            return ids[0]
        return ids

    _orig = _u.tokenize_chat_messages
    _fallback_warned = set()

    def _encode_plain_messages(tokenizer, messages):
        """对缺少 chat_template 的 tokenizer（如 Xenova/gpt-4o、Baichuan2）回退为纯文本编码计长。"""
        parts = []
        for m in messages:
            role = m.get('role', '') if isinstance(m, dict) else ''
            content = m.get('content', '') if isinstance(m, dict) else str(m)
            if isinstance(content, list):
                content = '\n'.join(
                    item.get('text', '') if isinstance(item, dict) else str(item)
                    for item in content
                )
            elif content is None:
                content = ''
            parts.append(f'{role}: {content}' if role else str(content))
        text = '\n'.join(parts)
        return _normalize(tokenizer.encode(text, add_special_tokens=True)) or []

    def _patched(tokenizer, messages, add_generation_prompt=True):
        if not getattr(tokenizer, 'chat_template', None):
            tok_key = getattr(tokenizer, 'name_or_path', None) or type(tokenizer).__name__
            if tok_key not in _fallback_warned:
                _fallback_warned.add(tok_key)
                print(
                    f'[sitecustomize] tokenizer ({tok_key}) 未配置 chat_template，'
                    f'回退为纯文本编码计长（不影响实际发送的 messages）',
                    flush=True,
                )
            return _encode_plain_messages(tokenizer, messages)
        result = tokenizer.apply_chat_template(
            messages, tokenize=True, add_generation_prompt=add_generation_prompt
        )
        normalized = _normalize(result)
        if normalized is not None:
            return normalized
        # 兜底：交给原实现处理
        return _orig(tokenizer, messages, add_generation_prompt)

    _u.tokenize_chat_messages = _patched

# 预热阶段只 prefill：把预热请求的 max_tokens 临时压到 1（WARMUP_MAX_TOKENS，默认 1）。
# 默认启用；WARMUP_MAX_TOKENS=0 关闭，沿用正式参数（详见 warmup_short.py）。
try:
    from warmup_short import install_if_enabled as _install_warmup_short
except Exception:  # 模块不存在时跳过
    pass
else:
    _install_warmup_short()
