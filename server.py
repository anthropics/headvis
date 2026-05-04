# Copyright 2026 Anthropic, PBC
# SPDX-License-Identifier: Apache-2.0
"""
headvis backend — Gemma-3 1B implementation.

4 endpoints implemented:
  add_custom_sequence   — tokenize + forward + extract attention
  delete_custom_sequence — file I/O
  save_umap_clusters     — file I/O
  project_to_umap        — forward + apply saved PCA rotation

2 stubbed (need SAE):
  qk_attributions, ov_attributions

    pip install fastapi uvicorn
    uvicorn server:app --host 0.0.0.0 --port 8080
"""

import os

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
import torch
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from transformers import AutoModelForCausalLM, AutoTokenizer

app = FastAPI(title="headvis backend")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["POST"],
    allow_headers=["*"],
)

DATA_DIR = Path("data")
# TODO: Update this to wherever you've downloaded the model.
DEFAULT_MODEL_DIR = "/root/headvis_assets/gemma3"
DEFAULT_MAX_LEN = 512


# --- Lazy model loading ---------------------------------------------------


@lru_cache(maxsize=1)
def get_model(model_dir: str):
    tok = AutoTokenizer.from_pretrained(model_dir, local_files_only=True)
    model = (
        AutoModelForCausalLM.from_pretrained(
            model_dir,
            local_files_only=True,
            torch_dtype=torch.bfloat16,
            attn_implementation="eager",
        )
        .to("cuda")
        .eval()
    )
    return tok, model


def model_from_context(ctx: dict):
    model_dir = ctx.get("model_dir", DEFAULT_MODEL_DIR)
    max_len = ctx.get("max_seq_len", DEFAULT_MAX_LEN)
    tok, model = get_model(model_dir)
    return tok, model, max_len


# --- Schemas --------------------------------------------------------------


class AttributionRequest(BaseModel):
    layer: int
    head: int
    seq_idx: str
    query_pos: int
    key_pos: int
    context: dict[str, Any] = {}


class CustomSequenceRequest(BaseModel):
    layer: int
    head: int
    text: str
    context: dict[str, Any] = {}


class CustomSequence(BaseModel):
    sequence_id: str
    tokens: list[str]
    attention_indices: list[int]
    attention_values: list[float]
    seq_len: int
    max_activation: float


class DeleteSequenceRequest(BaseModel):
    layer: int
    head: int
    sequence_id: str
    context: dict[str, Any] = {}


class SaveClustersRequest(BaseModel):
    layer: int
    head: int
    clusters: list[dict[str, Any]]
    context: dict[str, Any] = {}


class ProjectRequest(BaseModel):
    layer: int
    head: int
    seq_idx: str
    query_pos: int
    key_pos: int
    context: dict[str, Any] = {}


# --- Stubbed (need SAE) ---------------------------------------------------


@app.post("/api/head_vis/public/qk_attributions/v0")
def qk_attributions(req: AttributionRequest):
    raise HTTPException(501, "QK attribution requires a sparse feature dictionary — not implemented")


@app.post("/api/head_vis/public/ov_attributions/v0")
def ov_attributions(req: AttributionRequest):
    raise HTTPException(501, "OV attribution requires a sparse feature dictionary — not implemented")


# --- add_custom_sequence --------------------------------------------------


def _sparsify(attn: torch.Tensor, seq_len: int, topk: int = 30) -> tuple[list[int], list[float]]:
    k = min(topk, seq_len)
    vals, cols = attn.topk(k, dim=-1)
    vals_np = vals.float().cpu().numpy()
    cols_np = cols.cpu().numpy()
    indices, values = [], []
    for q in range(seq_len):
        for j in range(k):
            v = float(vals_np[q, j])
            if v <= 0.0:
                continue
            indices.append(q * seq_len + int(cols_np[q, j]))
            values.append(v)
    return indices, values


@app.post("/api/head_vis/public/add_custom_sequence/v0")
def add_custom_sequence(req: CustomSequenceRequest) -> CustomSequence:
    tok, model, max_len = model_from_context(req.context)
    cfg = model.config

    if not (0 <= req.layer < cfg.num_hidden_layers):
        raise HTTPException(400, f"layer {req.layer} out of range [0, {cfg.num_hidden_layers})")
    if not (0 <= req.head < cfg.num_attention_heads):
        raise HTTPException(400, f"head {req.head} out of range [0, {cfg.num_attention_heads})")

    enc = tok(req.text, return_tensors="pt", truncation=True, max_length=max_len).to("cuda")
    seq_len = int(enc.input_ids.shape[1])
    if seq_len < 2:
        raise HTTPException(400, "text too short after tokenization")

    with torch.no_grad():
        out = model(**enc, output_attentions=True)

    attn = out.attentions[req.layer][0, req.head, :seq_len, :seq_len]
    indices, values = _sparsify(attn, seq_len)

    # Max activation excludes position 0 (frontend convention).
    if seq_len >= 3:
        max_act = float(attn[1:, 1:].max())
    else:
        max_act = float(attn.max())

    tokens = [tok.decode([int(t)]) for t in enc.input_ids[0]]
    seq_id = "c" + hashlib.sha256(req.text.encode()).hexdigest()[:8]

    result = CustomSequence(
        sequence_id=seq_id,
        tokens=tokens,
        attention_indices=indices,
        attention_values=values,
        seq_len=seq_len,
        max_activation=max_act,
    )

    # Side-effect: persist to data/custom_sequences/L{l}H{h}.json.
    path = DATA_DIR / "custom_sequences" / f"L{req.layer}H{req.head}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = {"sequences": []}
    if path.exists():
        existing = json.loads(path.read_text())
    existing["sequences"] = [s for s in existing["sequences"] if s["sequence_id"] != seq_id]
    existing["sequences"].append(result.model_dump())
    path.write_text(json.dumps(existing))

    return result


# --- delete_custom_sequence -----------------------------------------------


@app.post("/api/head_vis/public/delete_custom_sequence/v0")
def delete_custom_sequence(req: DeleteSequenceRequest) -> dict[str, bool]:
    path = DATA_DIR / "custom_sequences" / f"L{req.layer}H{req.head}.json"
    if not path.exists():
        return {"deleted": False}
    data = json.loads(path.read_text())
    before = len(data.get("sequences", []))
    data["sequences"] = [s for s in data["sequences"] if s["sequence_id"] != req.sequence_id]
    path.write_text(json.dumps(data))
    return {"deleted": len(data["sequences"]) < before}


# --- save_umap_clusters ---------------------------------------------------


@app.post("/api/head_vis/public/save_umap_clusters/v0")
def save_umap_clusters(req: SaveClustersRequest) -> dict[str, bool]:
    path = DATA_DIR / "umap" / f"L{req.layer}H{req.head}.json"
    if not path.exists():
        raise HTTPException(404, f"No UMAP data for L{req.layer}H{req.head}")
    data = json.loads(path.read_text())
    data["clusters"] = req.clusters
    path.write_text(json.dumps(data))
    return {"saved": True}


# --- project_to_umap ------------------------------------------------------


@app.post("/api/head_vis/public/project_to_umap/v0")
def project_to_umap(req: ProjectRequest) -> dict[str, Any]:
    tok, model, max_len = model_from_context(req.context)
    cfg = model.config

    if not (0 <= req.layer < cfg.num_hidden_layers):
        raise HTTPException(400, f"layer out of range")
    if not (0 <= req.head < cfg.num_attention_heads):
        raise HTTPException(400, f"head out of range")

    # Load saved PCA rotation.
    pca_path = DATA_DIR / "umap" / f"L{req.layer}H{req.head}_pca.npz"
    if not pca_path.exists():
        raise HTTPException(404, f"No saved PCA rotation for L{req.layer}H{req.head}")
    pca = np.load(pca_path)

    # Check if this exact point is already in the cloud.
    cloud_path = DATA_DIR / "umap" / f"L{req.layer}H{req.head}.json"
    cloud = json.loads(cloud_path.read_text())
    for i, (sid, tq, tk) in enumerate(zip(cloud["seq_idx"], cloud["top_q"], cloud["top_k"])):
        if str(sid) == str(req.seq_idx) and tq == req.query_pos and tk == req.key_pos:
            return {"found_in_cloud": True, "existing_index": i}

    # Resolve text. Custom sequences (c-prefix) come from custom_sequences/;
    # dataset sequences need their tokens from umap/sequences.json.
    if req.seq_idx.startswith("c"):
        cs_path = DATA_DIR / "custom_sequences" / f"L{req.layer}H{req.head}.json"
        if not cs_path.exists():
            raise HTTPException(404, "custom sequence file not found")
        cs_data = json.loads(cs_path.read_text())
        match = next((s for s in cs_data["sequences"] if s["sequence_id"] == req.seq_idx), None)
        if match is None:
            raise HTTPException(404, f"custom sequence {req.seq_idx} not found")
        text = "".join(match["tokens"][1:])  # skip <bos>, re-tokenize adds it back
    else:
        seq_tokens = json.loads((DATA_DIR / "umap" / "sequences.json").read_text()).get(str(req.seq_idx))
        if seq_tokens is None:
            raise HTTPException(404, f"sequence {req.seq_idx} not in token lookup")
        text = "".join(seq_tokens[1:])

    enc = tok(text, return_tensors="pt", truncation=True, max_length=max_len).to("cuda")
    seq_len = int(enc.input_ids.shape[1])
    if req.query_pos >= seq_len or req.key_pos >= seq_len:
        raise HTTPException(400, f"position out of range for seq_len={seq_len}")

    # Hook Q/K/V/O for the requested layer.
    captured = {}
    attn_mod = model.model.layers[req.layer].self_attn
    hooks = [
        attn_mod.q_proj.register_forward_hook(lambda m, i, o: captured.__setitem__("q", o)),
        attn_mod.k_proj.register_forward_hook(lambda m, i, o: captured.__setitem__("k", o)),
        attn_mod.v_proj.register_forward_hook(lambda m, i, o: captured.__setitem__("v", o)),
        attn_mod.o_proj.register_forward_hook(lambda m, i, o: captured.__setitem__("o", i[0])),
    ]
    try:
        with torch.no_grad():
            model(**enc)
            n_heads, n_kv, head_dim = cfg.num_attention_heads, cfg.num_key_value_heads, cfg.head_dim
            q = captured["q"].view(1, seq_len, n_heads, head_dim).transpose(1, 2)
            k = captured["k"].view(1, seq_len, n_kv, head_dim).transpose(1, 2)
            v = captured["v"].view(1, seq_len, n_kv, head_dim).transpose(1, 2)
            o = captured["o"].view(1, seq_len, n_heads, head_dim).transpose(1, 2)
            # Pre-RoPE, post-norm — matches the pipeline's PCA fitting.
            q = attn_mod.q_norm(q)
            k = attn_mod.k_norm(k)
            q_vec = q[0, req.head, req.query_pos].float().cpu().numpy()
            k_vec = k[0, 0, req.key_pos].float().cpu().numpy()  # MQA: single K/V head
            v_vec = v[0, 0, req.key_pos].float().cpu().numpy()
            o_vec = o[0, req.head, req.query_pos].float().cpu().numpy()
    finally:
        for h in hooks:
            h.remove()

    def apply_pca(vec, prefix):
        components = pca[f"{prefix}_components"]  # (3, head_dim)
        mean = pca[f"{prefix}_mean"]
        return (components @ (vec - mean)).tolist()

    tokens = [tok.decode([int(t)]) for t in enc.input_ids[0]]

    return {
        "found_in_cloud": False,
        "found_in_projected": False,
        "point": {
            "seq_idx": req.seq_idx,
            "top_q": req.query_pos,
            "top_k": req.key_pos,
            "norm": float(np.linalg.norm(q_vec)),
            "pca": {
                "Q": apply_pca(q_vec, "Q"),
                "K": apply_pca(k_vec, "K"),
                "V": apply_pca(v_vec, "V"),
                "O": apply_pca(o_vec, "O"),
            },
            "umap_views": [],
            "tokens": tokens,
        },
    }
