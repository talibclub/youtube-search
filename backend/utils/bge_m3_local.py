"""Lightweight local CPU BAAI/bge-m3 (1024-dim) ONNX embedder.

Uses onnxruntime + tokenizers + huggingface_hub (no PyTorch required).
Produces L2-normalized CLS-pooled 1024-dim vectors compatible with Cloudflare
Workers AI `@cf/baai/bge-m3`.
"""

import os
import threading
from typing import List

import numpy as np
import onnxruntime as ort
from huggingface_hub import hf_hub_download
from tokenizers import Tokenizer

_LOCK = threading.Lock()
_SESSION = None
_TOKENIZER = None
_OUTPUT_NAME = None


def _get_engine(model_repo: str = "Xenova/bge-m3", onnx_file: str = "onnx/model_int8.onnx"):
    global _SESSION, _TOKENIZER, _OUTPUT_NAME
    if _SESSION is not None and _TOKENIZER is not None:
        return _SESSION, _TOKENIZER, _OUTPUT_NAME

    with _LOCK:
        if _SESSION is not None and _TOKENIZER is not None:
            return _SESSION, _TOKENIZER, _OUTPUT_NAME

        tok_path = hf_hub_download(repo_id=model_repo, filename="tokenizer.json")
        model_path = hf_hub_download(repo_id=model_repo, filename=onnx_file)

        tok = Tokenizer.from_file(tok_path)
        tok.enable_truncation(max_length=512)
        tok.enable_padding(pad_id=1, pad_token="<pad>")

        sess_opts = ort.SessionOptions()
        sess_opts.intra_op_num_threads = max(1, (os.cpu_count() or 4))
        sess_opts.inter_op_num_threads = 1
        sess_opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

        sess = ort.InferenceSession(model_path, sess_options=sess_opts, providers=["CPUExecutionProvider"])
        out_names = [o.name for o in sess.get_outputs()]
        out_name = "sentence_embedding" if "sentence_embedding" in out_names else out_names[0]

        _SESSION = sess
        _TOKENIZER = tok
        _OUTPUT_NAME = out_name
        return _SESSION, _TOKENIZER, _OUTPUT_NAME


def embed_texts_bge_m3_local(texts: List[str], batch_size: int = 8) -> List[List[float]]:
    """Generate L2-normalized 1024-dim BAAI/bge-m3 embeddings locally on CPU."""
    if not texts:
        return []

    sess, tok, out_name = _get_engine()
    input_names = {i.name for i in sess.get_inputs()}
    all_vecs: List[List[float]] = []

    for i in range(0, len(texts), batch_size):
        batch = [(t or "").strip() or " " for t in texts[i : i + batch_size]]
        encodings = tok.encode_batch(batch)
        input_ids = np.array([e.ids for e in encodings], dtype=np.int64)
        attention_mask = np.array([e.attention_mask for e in encodings], dtype=np.int64)

        feed = {"input_ids": input_ids, "attention_mask": attention_mask}
        if "token_type_ids" in input_names:
            feed["token_type_ids"] = np.zeros_like(input_ids, dtype=np.int64)

        outputs = sess.run([out_name], feed)[0]
        # BGE-M3 dense embedding is CLS token (index 0) L2-normalized
        if outputs.ndim == 3:
            vecs = outputs[:, 0, :]
        else:
            vecs = outputs

        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        norms = np.where(norms == 0, 1.0, norms)
        vecs = (vecs / norms).astype(np.float32)
        all_vecs.extend(vecs.tolist())

    return all_vecs
