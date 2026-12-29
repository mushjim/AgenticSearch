"""Local encoders. Only an explicit build can fetch the pinned ONNX export."""
import hashlib
import json
from pathlib import Path
from typing import Protocol

import numpy as np

from .schemas import ROOT
from .store import save, digest

MODEL_DIR = ROOT / "data/models/bge-small-zh-v1.5"
REPO = "Xenova/bge-small-zh-v1.5"
REVISION = "75c43b069aac4d136ba6bc1122f995fedcfd2781"
FILES = {
    "onnx/model.onnx": "69a0b846f4f116b5e6aabf9546ea6754d02264f3211a13a1bd69b31b8040749a",
    "tokenizer.json": "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26",
}


class Embedder(Protocol):
    model: str
    dimension: int

    def encode_documents(self, texts: list[str], batch_size: int = 64) -> np.ndarray: ...
    def encode_query(self, text: str) -> np.ndarray: ...


def normalize(x):
    x = np.asarray(x, dtype=np.float32)
    return x / np.maximum(np.linalg.norm(x, axis=-1, keepdims=True), 1e-12)


class BGEOnnxEmbedder:
    model = "BAAI/bge-small-zh-v1.5"
    dimension = 512

    def __init__(self, folder=MODEL_DIR, download=False):
        import onnxruntime as ort
        from tokenizers import Tokenizer, Padding, Truncation

        folder = Path(folder)
        for name, expected in FILES.items():
            path = folder/name
            if download and not path.exists():
                from huggingface_hub import hf_hub_download
                hf_hub_download(REPO, name, revision=REVISION, local_dir=folder, token=False)
            if digest(path.read_bytes()) != expected:
                raise ValueError(f"模型文件校验失败 {name}")
        tokenizer = Tokenizer.from_file(str(folder/"tokenizer.json"))
        tokenizer.truncation = Truncation(max_length=512)
        tokenizer.padding = Padding()
        self.tokenizer = tokenizer.compile()
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 4
        providers = [p for p in ("CUDAExecutionProvider", "CPUExecutionProvider")
                     if p in ort.get_available_providers()]
        self.session = ort.InferenceSession(str(folder/"onnx/model.onnx"), opts, providers=providers)

    def encode_documents(self, texts, batch_size=64):
        if batch_size < 1:
            raise ValueError("batch_size 必须为正整数")
        result = np.empty((len(texts), self.dimension), dtype=np.float32)
        # Limit attention memory and avoid padding short notes to the longest in the corpus.
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
        start = 0
        while start < len(order):
            batch = order[start:start+min(batch_size, 16 if len(texts[order[start]]) > 240 else 32)]
            enc = self.tokenizer.encode_batch([texts[i] for i in batch])
            inputs = {name: np.asarray([getattr(e, field) for e in enc], dtype=np.int64)
                      for name, field in (("input_ids", "ids"), ("attention_mask", "attention_mask"),
                                          ("token_type_ids", "type_ids"))}
            result[batch] = normalize(self.session.run(None, inputs)[0][:, 0])
            start += len(batch)
        return result

    def encode_query(self, text):
        return self.encode_documents(["为这个句子生成表示以用于检索相关文章：" + text])[0]


class DeterministicHashEmbedder:
    model = "hash-bigram-v1"

    def __init__(self, dimension=512):
        self.dimension = dimension

    def encode_documents(self, texts, batch_size=64):
        from .retrieval import jieba
        result = np.zeros((len(texts), self.dimension), dtype=np.float32)
        for i, text in enumerate(texts):
            for term in [*jieba.lcut(text, HMM=False), *(text[j:j+2] for j in range(len(text)-1))] or [""]:
                h = hashlib.blake2s(term.encode(), digest_size=4).digest()
                result[i, int.from_bytes(h, "little") % self.dimension] += 1
        return normalize(result)

    def encode_query(self, text):
        return self.encode_documents([text])[0]


def encode_pool(folder, posts, embedder: Embedder, cache=None):
    ids = [p["post_id"] for p in posts]
    meta = dict(model=embedder.model, dimension=embedder.dimension, format_version=1,
                corpus_sha256=digest((folder/"community_pool.jsonl").read_bytes()),
                revision=REVISION if embedder.model == BGEOnnxEmbedder.model else None)
    matrix = None
    if cache and (cache/"embedding_meta.json").exists():
        old = json.loads((cache/"embedding_meta.json").read_text("utf-8"))
        if (all(old.get(k) == v for k, v in meta.items()) and (cache/"embeddings.npy").exists()
                and old.get("sha256") == digest((cache/"embeddings.npy").read_bytes())):
            matrix = np.load(cache/"embeddings.npy", allow_pickle=False)
    if matrix is None:
        texts = [f"{p['title']}\n{' '.join(p['tags'])}\n{p['text'][:512]}" for p in posts]
        matrix = embedder.encode_documents(texts)
    np.save(folder/"embeddings.npy", matrix, allow_pickle=False)
    meta["sha256"] = digest((folder/"embeddings.npy").read_bytes())
    save(folder/"embedding_ids.json", ids)
    save(folder/"embedding_meta.json", meta)
    return matrix
