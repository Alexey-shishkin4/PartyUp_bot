"""E5 on CPU. Create a single encoder per worker."""

from pathlib import Path
import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

from .rules import clean


def make_session(model, threads, provider):
    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    options.log_severity_level = 3
    options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    providers = ort.get_available_providers()
    if provider not in providers:
        raise ValueError(f"ONNX Runtime provider {provider} unavailable: {providers}")
    if provider == "DmlExecutionProvider":
        options.enable_mem_pattern = False
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    return ort.InferenceSession(str(model), sess_options=options, providers=[provider])


def encode_batch(session, batch, pad_id, output_name, *, e5_dimension=None):
    shape = (len(batch), max(len(item.ids) for item in batch))
    ids = np.full(shape, pad_id, dtype=np.int64)
    mask = np.zeros(shape, dtype=np.int64)
    for row, item in enumerate(batch):
        size = len(item.ids)
        ids[row, :size] = item.ids
        mask[row, :size] = item.attention_mask
    feeds = {"input_ids": ids, "attention_mask": mask}
    inputs = {node.name for node in session.get_inputs()}
    if "token_type_ids" in inputs:
        feeds["token_type_ids"] = np.zeros_like(ids)
    output = session.run([output_name], feeds)[0]
    if e5_dimension is not None:
        if output.ndim != 3:
            raise ValueError(f"E5 requires token embeddings, got {output.shape}")
        mask_float = mask.astype(np.float32)
        dense = np.einsum("ijk,ij->ik", output, mask_float) / mask_float.sum(axis=1, keepdims=True)
    else:
        dense = output[:, 0, :] if output.ndim == 3 else output
    dense = np.asarray(dense, dtype=np.float32)
    dimension = e5_dimension or 1024
    if dense.shape != (len(batch), dimension):
        raise ValueError(f"Unexpected model output shape {dense.shape}, expected {dimension} columns")
    unit = np.linalg.norm(dense, axis=1, keepdims=True)
    if not np.isfinite(dense).all() or np.any(unit == 0):
        raise ValueError("Non-finite or zero embeddings")
    return dense / unit


class Encoder:
    def __init__(self, directory=None, threads=2):
        folder = (
            Path(directory) if directory else Path(__file__).resolve().parents[1] / "models/e5_small"
        )
        self.tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=96)
        self.pad = self.tokenizer.token_to_id("<pad>")
        if self.pad is None:
            raise ValueError("Missing pad token")
        self.session = make_session(folder / "model.onnx", threads, "CPUExecutionProvider")

    def encode(self, bios):
        texts = [clean(x or "") for x in bios]
        result = np.zeros((len(texts), 384), dtype=np.float32)
        indices = [i for i, t in enumerate(texts) if t]
        if not indices:
            return result
        tokens = self.tokenizer.encode_batch(["query: " + texts[i] for i in indices])
        order = sorted(range(len(tokens)), key=lambda i: len(tokens[i].ids))
        for s in range(0, len(tokens), 32):
            batch = order[s : s + 32]
            result[[indices[i] for i in batch]] = encode_batch(
                self.session, [tokens[i] for i in batch], self.pad, "last_hidden_state", e5_dimension=384
            )
        return result
