"""Pinned local BGE encoder. Only the explicit setup command accesses the network."""

import hashlib
import logging
import os
import tempfile
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from bae_pilot.domain import AppError

logger = logging.getLogger(__name__)

_DEFAULT_ENDPOINT = "https://huggingface.co"
_REPO_PATH = "/Xenova/bge-small-zh-v1.5/resolve/75c43b069aac4d136ba6bc1122f995fedcfd2781/"
_FILES = {
    "tokenizer.json": (
        "tokenizer.json",
        439125,
        "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26",
    ),
    "model_quantized.onnx": (
        "onnx/model_quantized.onnx",
        24010842,
        "15b717c382bcb518ba457b93ea6850ede7f4f1cd8937454aa06972366cd19bcc",
    ),
}


def _base_url() -> str:
    endpoint = (
        os.environ.get("BAEPILOT_HF_ENDPOINT") or os.environ.get("HF_ENDPOINT") or _DEFAULT_ENDPOINT
    ).rstrip("/")
    parsed = urlsplit(endpoint)
    if parsed.scheme != "https" or not parsed.netloc:
        raise AppError("invalid_semantic_endpoint", 400)
    return endpoint + _REPO_PATH


def _verified(name, stream):
    _, size, digest = _FILES[name]
    value = stream.read(size + 1)
    if len(value) != size or hashlib.sha256(value).hexdigest() != digest:
        raise AppError("semantic_model_invalid", 503)
    return value


def install(directory: Path):
    directory.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=directory) as staging:
        for name, (url_path, _, _) in _FILES.items():
            destination = directory / name
            if destination.exists():
                with destination.open("rb") as stream:
                    _verified(name, stream)
                continue
            with urllib.request.urlopen(_base_url() + url_path, timeout=60) as stream:
                (Path(staging) / name).write_bytes(_verified(name, stream))
        for file in Path(staging).iterdir():
            file.replace(directory / file.name)
    load_encoder(directory, "required")


def load_encoder(directory: Path, mode: str):
    if mode == "off" or (mode == "auto" and not directory.exists()):
        return None
    try:
        assets = {}
        for name in _FILES:
            with (directory / name).open("rb") as stream:
                assets[name] = _verified(name, stream)
        return LocalEncoder(assets)
    except FileNotFoundError:
        error = "semantic_model_missing"
    except ImportError:
        error = "semantic_dependency_missing"
    except AppError as exc:
        error = exc.code
    except Exception:
        error = "semantic_model_unavailable"
    if mode == "required":
        raise AppError(error, 503)
    logger.warning("semantic_fallback", extra={"error_code": error})
    return None


class LocalEncoder:
    def __init__(self, assets):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.tokenizer = Tokenizer.from_buffer(assets["tokenizer.json"])
        self.tokenizer.enable_padding()
        self.tokenizer.enable_truncation(max_length=256)
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        self.session = ort.InferenceSession(
            assets["model_quantized.onnx"], sess_options=options, providers=["CPUExecutionProvider"]
        )

    def encode(self, texts):
        import numpy as np

        vectors = []
        for start in range(0, len(texts), 16):
            batch = self.tokenizer.encode_batch(texts[start : start + 16])
            inputs = {
                key: np.asarray([getattr(row, attr) for row in batch], dtype=np.int64)
                for key, attr in (
                    ("input_ids", "ids"),
                    ("attention_mask", "attention_mask"),
                    ("token_type_ids", "type_ids"),
                )
            }
            cls = self.session.run(["last_hidden_state"], inputs)[0][:, 0, :]
            norm = np.linalg.norm(cls, axis=1, keepdims=True)
            if not np.isfinite(norm).all() or (norm == 0).any():
                raise AppError("semantic_vector_invalid", 503)
            vectors.extend(cls / norm)
        return vectors
