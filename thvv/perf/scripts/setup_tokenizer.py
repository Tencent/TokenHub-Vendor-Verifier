#!/usr/bin/env python3
"""下载/校验 tokenizer（通过 ModelScope，与 evalscope 加载源保持一致）。"""

import os
import sys

TOKENIZER_NAME = os.environ.get("TOKENIZER", "ZhipuAI/GLM-4.6")


def _load(tok_name: str, local_files_only: bool = False):
    from modelscope import AutoTokenizer

    try:
        return AutoTokenizer.from_pretrained(
            tok_name, trust_remote_code=True, local_files_only=local_files_only
        )
    except AttributeError as e:
        if "max_position_embeddings" in str(e):
            return AutoTokenizer.from_pretrained(
                tok_name, trust_remote_code=False, local_files_only=local_files_only
            )
        raise


def _download_and_verify():
    """从 ModelScope 下载 tokenizer 并验证可离线加载（local_files_only=True）。

    不再静默回落到 transformers/HuggingFace：evalscope 实际只通过 modelscope 加载，
    回落 HF 只会掩盖 404 问题，导致压测启动时才失败。
    """
    print(f"[info] 开始从 ModelScope 下载 {TOKENIZER_NAME} …")
    try:
        _load(TOKENIZER_NAME, local_files_only=False)
        _load(TOKENIZER_NAME, local_files_only=True)
        print(f"[OK] {TOKENIZER_NAME} 下载完成并验证通过 (via modelscope)")
        return True
    except Exception as e:
        print(
            f"[fail] 从 ModelScope 下载 tokenizer 失败 ({TOKENIZER_NAME}): {e}\n"
            f"       提示：evalscope 通过 ModelScope 加载分词器，请确认该仓库在 modelscope.cn 存在\n"
            f"       （例如 ZhipuAI/GLM-4.6、MiniMax/MiniMax-M2、LLM-Research/Meta-Llama-3.1-8B-Instruct、01ai/Yi-1.5-34B-Chat）。",
            file=sys.stderr,
        )
        return False


def main():
    print(f"[tokenizer] {TOKENIZER_NAME}")
    if not _download_and_verify():
        sys.exit(1)


if __name__ == "__main__":
    main()
