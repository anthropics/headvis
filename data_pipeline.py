# Copyright 2026 Anthropic, PBC
# SPDX-License-Identifier: Apache-2.0
"""
headvis data pipeline — Gemma-3 1B implementation.

Two-pass design:
  Pass 1: walk N_SEQUENCES, accumulate metrics, track per-head max_activation,
          stash Q/K/V/O vectors at high-attention positions for PCA.
  Pass 2: decile-partition max_activations, pick SAMPLES_PER_INTERVAL per bucket
          per head, re-forward the union set, extract + sparsify attention.

All HF access is local_files_only; offline env vars are set at import time.
"""

import os

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("HF_DATASETS_OFFLINE", "1")

import argparse
import json
import math
import time
from collections import defaultdict
from pathlib import Path

import numpy as np
import torch
from datasets import load_dataset
from sklearn.decomposition import PCA
from transformers import AutoModelForCausalLM, AutoTokenizer
from transformers.models.gemma3.modeling_gemma3 import apply_rotary_pos_emb


# --- Configuration --------------------------------------------------------

# TODO: Update these paths to wherever you've downloaded the model and dataset.
MODEL_DIR = "/root/headvis_assets/gemma3"
DATASET_GLOB = "/root/headvis_assets/dataset/train-*.parquet"

N_SEQUENCES = 5000
MAX_SEQ_LEN = 512  # sliding-window layers have window=512, so this unifies all layers
BATCH_SIZE = 32

N_INTERVALS = 10
SAMPLES_PER_INTERVAL = 20

# Attention sparsification: keep top-k entries per query row, dropping values
# below the threshold. Most rows dump mass on <bos> and have a long tail of
# near-zero entries; the threshold prunes the tail.
SPARSE_TOPK_PER_ROW = 8
SPARSE_MIN_VALUE = 0.005

# PCA cloud: cap stashed points per head; reservoir-sample beyond this.
PCA_POINTS_PER_HEAD = 3000
PCA_STASH_THRESHOLD = 0.15  # only stash (q,k) pairs with attn >= this

# Gemma-3 1B: 26 layers × 4 heads.
N_LAYERS = 26
N_HEADS = 4
HEADS_TO_STUDY = [(l, h) for l in range(N_LAYERS) for h in range(N_HEADS)]

# Sequences to exclude from the scan. Filtered at load time so all outputs
# (heads/, umap/, sequences.json) are consistently clean.
BLOCKLIST_SEQ_IDS = frozenset({
    76, 190, 265, 1577, 2188, 2918, 3296, 3369, 3829, 4401, 4757, 4908,
})


# --- Model wrapper --------------------------------------------------------


class GemmaWithHooks:
    """Loads Gemma-3 and registers hooks to capture Q/K/V/O projections per layer."""

    def __init__(self, model_dir: str, device: str = "cuda"):
        self.device = device
        self.tok = AutoTokenizer.from_pretrained(model_dir, local_files_only=True)
        # Gemma's tokenizer defaults to left-padding (for generation). All slicing
        # here assumes real tokens at [0, L), so force right-padding.
        self.tok.padding_side = "right"
        self.model = (
            AutoModelForCausalLM.from_pretrained(
                model_dir,
                local_files_only=True,
                torch_dtype=torch.bfloat16,
                attn_implementation="eager",
            )
            .to(device)
            .eval()
        )
        cfg = self.model.config
        self.n_layers = cfg.num_hidden_layers
        self.n_heads = cfg.num_attention_heads
        self.n_kv = cfg.num_key_value_heads
        self.head_dim = cfg.head_dim
        self.rotary_global = self.model.model.rotary_emb
        self.rotary_local = self.model.model.rotary_emb_local
        self.is_sliding = [self.model.model.layers[i].self_attn.is_sliding for i in range(self.n_layers)]

        self._captured: dict[str, torch.Tensor] = {}
        self._hooks = []

    def _make_out_hook(self, key):
        def h(mod, inp, out):
            self._captured[key] = out
        return h

    def _make_in_hook(self, key):
        def h(mod, inp, out):
            self._captured[key] = inp[0]
        return h

    def register_hooks(self):
        for li in range(self.n_layers):
            attn = self.model.model.layers[li].self_attn
            self._hooks.append(attn.q_proj.register_forward_hook(self._make_out_hook(f"q{li}")))
            self._hooks.append(attn.k_proj.register_forward_hook(self._make_out_hook(f"k{li}")))
            self._hooks.append(attn.v_proj.register_forward_hook(self._make_out_hook(f"v{li}")))
            self._hooks.append(attn.o_proj.register_forward_hook(self._make_in_hook(f"o{li}")))

    def remove_hooks(self):
        for h in self._hooks:
            h.remove()
        self._hooks.clear()

    def tokenize(self, texts: list[str]) -> dict:
        return self.tok(
            texts,
            return_tensors="pt",
            truncation=True,
            max_length=MAX_SEQ_LEN,
            padding="max_length",
        ).to(self.device)

    @torch.no_grad()
    def forward(self, batch: dict):
        """Returns (attentions: list of (B,H,S,S), captured: dict of raw proj outputs)."""
        self._captured.clear()
        out = self.model(**batch, output_attentions=True)
        return out.attentions, dict(self._captured)

    @torch.no_grad()
    def recompute_presoftmax(self, captured: dict, seq_len: int, position_ids: torch.Tensor):
        """
        From hooked q_proj/k_proj outputs, recompute pre-softmax QK scores per layer.
        Returns list of (B, n_heads, S, S) tensors, one per layer.
        Uses the correct rotary embedding (global vs local) per layer.
        """
        # Precompute (cos, sin) for both rotary variants.
        dummy = captured["q0"]
        cos_g, sin_g = self.rotary_global(dummy, position_ids)
        cos_l, sin_l = self.rotary_local(dummy, position_ids)

        scores_per_layer = []
        for li in range(self.n_layers):
            attn_mod = self.model.model.layers[li].self_attn
            q = captured[f"q{li}"].view(-1, seq_len, self.n_heads, self.head_dim).transpose(1, 2)
            k = captured[f"k{li}"].view(-1, seq_len, self.n_kv, self.head_dim).transpose(1, 2)
            q = attn_mod.q_norm(q)
            k = attn_mod.k_norm(k)
            cos, sin = (cos_l, sin_l) if self.is_sliding[li] else (cos_g, sin_g)
            q, k = apply_rotary_pos_emb(q, k, cos, sin)
            k = k.repeat_interleave(self.n_heads // self.n_kv, dim=1)
            scores = (q @ k.transpose(-1, -2)) * attn_mod.scaling
            scores_per_layer.append(scores)
        return scores_per_layer

    @torch.no_grad()
    def extract_qkvo(self, captured: dict, layer: int, seq_len: int) -> tuple[torch.Tensor, ...]:
        """
        Extract per-head Q/K/V/O vectors for a single layer from hook captures.
        Q and O are per-head; K and V are broadcast (MQA shares one K/V head).
        Returns tensors shaped (B, n_heads, S, head_dim), pre-RoPE (content vectors).
        """
        attn_mod = self.model.model.layers[layer].self_attn
        q = captured[f"q{layer}"].view(-1, seq_len, self.n_heads, self.head_dim).transpose(1, 2)
        k = captured[f"k{layer}"].view(-1, seq_len, self.n_kv, self.head_dim).transpose(1, 2)
        v = captured[f"v{layer}"].view(-1, seq_len, self.n_kv, self.head_dim).transpose(1, 2)
        o = captured[f"o{layer}"].view(-1, seq_len, self.n_heads, self.head_dim).transpose(1, 2)
        q = attn_mod.q_norm(q)
        k = attn_mod.k_norm(k)
        k = k.expand(-1, self.n_heads, -1, -1)
        v = v.expand(-1, self.n_heads, -1, -1)
        return q, k, v, o


# --- Metric accumulator ---------------------------------------------------


class MetricAccumulator:
    """
    Running-mean accumulators for per-head scalar metrics.
    All metrics are means over (sequence, query-position) pairs, computed incrementally.
    """

    def __init__(self, n_layers: int, n_heads: int):
        shape = (n_layers, n_heads)
        self.count = np.zeros(shape, dtype=np.int64)
        self.self_attn_sum = np.zeros(shape, dtype=np.float64)
        self.prev_tok_sum = np.zeros(shape, dtype=np.float64)
        self.entropy_sum = np.zeros(shape, dtype=np.float64)
        self.qk_dist_sum = np.zeros(shape, dtype=np.float64)
        self.qk_dist_sq_sum = np.zeros(shape, dtype=np.float64)
        self.induction_sum = np.zeros(shape, dtype=np.float64)
        self.induction_count = np.zeros(shape, dtype=np.int64)
        self.logit_std_sum = np.zeros(shape, dtype=np.float64)
        self.logit_margin_sum = np.zeros(shape, dtype=np.float64)
        self.logit_z_sum = np.zeros(shape, dtype=np.float64)
        # Token-entropy: track token_id counts at high-attention q/k positions.
        self.q_token_counts = [[defaultdict(int) for _ in range(n_heads)] for _ in range(n_layers)]
        self.k_token_counts = [[defaultdict(int) for _ in range(n_heads)] for _ in range(n_layers)]

    def update(
        self,
        attentions: list[torch.Tensor],
        presoftmax: list[torch.Tensor],
        input_ids: torch.Tensor,
        attn_mask: torch.Tensor,
    ):
        B, S = input_ids.shape
        device = input_ids.device
        n_layers = len(attentions)
        n_heads = attentions[0].shape[1]

        # valid_q[b, q] = True if position q is real (not padding) and q >= 1 (skip <bos>).
        valid_q = attn_mask.bool().clone()
        valid_q[:, 0] = False  # (B, S)
        total_q = int(valid_q.sum().item())
        vq = valid_q.float().unsqueeze(1)  # (B, 1, S) — broadcasts over heads

        pos = torch.arange(S, device=device, dtype=torch.float32)
        dist_matrix = (pos.unsqueeze(0) - pos.unsqueeze(1)).abs()  # (S, S)
        causal_valid = torch.tril(torch.ones(S, S, dtype=torch.bool, device=device))  # (S, S)
        q_idx = torch.arange(S, device=device)
        k_prev = (q_idx - 1).clamp_min(0)
        n_valid_per_row = causal_valid.sum(dim=-1).float().clamp_min(1)  # (S,)

        # Induction target mask, computed once per batch (layer-independent).
        ids = input_ids
        eq = ids.unsqueeze(2) == ids.unsqueeze(1)  # (B, S, S)
        ind_tgt = torch.zeros_like(eq)
        ind_tgt[:, :, 1:] = eq[:, :, :-1]
        ind_tgt &= torch.tril(torch.ones(S, S, dtype=torch.bool, device=device), diagonal=0)
        has_target = (ind_tgt.any(dim=-1) & valid_q).float().unsqueeze(1)  # (B, 1, S)
        ind_tgt_f = ind_tgt.float().unsqueeze(1)  # (B, 1, S, S)
        ind_cnt = int(has_target.sum().item())

        ids_cpu = input_ids.cpu().numpy()
        self.count += total_q
        self.induction_count += ind_cnt

        # Per-layer accumulation keeps intermediates at ~(B,H,S,S) instead of (L,B,H,S,S).
        for li in range(n_layers):
            a = attentions[li].float()      # (B, H, S, S)
            s = presoftmax[li].float()      # (B, H, S, S)

            # self / previous-token scores: gather diagonal and subdiagonal, mask, sum over (b, q).
            self_vals = a[:, :, q_idx, q_idx]      # (B, H, S)
            prev_vals = a[:, :, q_idx, k_prev]     # (B, H, S)
            self.self_attn_sum[li] += (self_vals * vq).sum(dim=(0, 2)).cpu().numpy()
            self.prev_tok_sum[li] += (prev_vals * vq).sum(dim=(0, 2)).cpu().numpy()

            # pattern entropy: per-row -Σ p log p. Padded key columns are 0 in the
            # post-softmax output (eager attn), contributing -1e-12·log(1e-12)≈0.
            a_clamped = a.clamp_min(1e-12)
            ent = -(a_clamped * a_clamped.log()).sum(dim=-1)  # (B, H, S)
            self.entropy_sum[li] += (ent * vq).sum(dim=(0, 2)).cpu().numpy()

            # qk distance: attention-weighted |q - k|.
            qk_d = (a * dist_matrix).sum(dim=-1) * vq  # (B, H, S)
            self.qk_dist_sum[li] += qk_d.sum(dim=(0, 2)).cpu().numpy()
            self.qk_dist_sq_sum[li] += (qk_d ** 2).sum(dim=(0, 2)).cpu().numpy()

            # logit stats: pre-softmax, causal-masked, per-row mean/std/top-2.
            s_filled = s.masked_fill(~causal_valid, -1e9)
            s_sum = s.masked_fill(~causal_valid, 0.0).sum(dim=-1)  # (B,H,S)
            s_mean = s_sum / n_valid_per_row
            s_sq_sum = (s * s).masked_fill(~causal_valid, 0.0).sum(dim=-1)
            s_var = (s_sq_sum / n_valid_per_row - s_mean ** 2).clamp_min(0)
            s_std = s_var.sqrt()  # (B,H,S)
            top2 = s_filled.topk(2, dim=-1).values  # (B,H,S,2)
            margin = top2[..., 0] - top2[..., 1]
            z = (top2[..., 0] - s_mean) / s_std.clamp_min(1e-6)
            self.logit_std_sum[li] += (s_std * vq).sum(dim=(0, 2)).cpu().numpy()
            self.logit_margin_sum[li] += (margin * vq).sum(dim=(0, 2)).cpu().numpy()
            self.logit_z_sum[li] += (z * vq).sum(dim=(0, 2)).cpu().numpy()

            # induction: sum attention to j+1 positions where token[j]==token[q].
            ind_mass = (a * ind_tgt_f).sum(dim=-1)  # (B, H, S)
            self.induction_sum[li] += (ind_mass * has_target).sum(dim=(0, 2)).cpu().numpy()

            # token entropy tally: top (q,k) excluding pos 0.
            a_no0 = a.clone()
            a_no0[:, :, 0, :] = -1.0
            a_no0[:, :, :, 0] = -1.0
            top_flat = a_no0.view(B, n_heads, S * S).argmax(dim=-1)  # (B, H)
            top_q = (top_flat // S).cpu().numpy()
            top_k = (top_flat % S).cpu().numpy()
            for b in range(B):
                for h in range(n_heads):
                    self.q_token_counts[li][h][int(ids_cpu[b, top_q[b, h]])] += 1
                    self.k_token_counts[li][h][int(ids_cpu[b, top_k[b, h]])] += 1

    def finalize(self) -> dict[tuple[int, int], dict[str, float]]:
        def token_entropy(counts: dict[int, int]) -> float:
            total = sum(counts.values())
            if total == 0:
                return 0.0
            p = np.array(list(counts.values()), dtype=np.float64) / total
            return float(-(p * np.log(p + 1e-12)).sum())

        out = {}
        cnt = self.count.clip(min=1)
        ind_cnt = self.induction_count.clip(min=1)
        qk_mean = self.qk_dist_sum / cnt
        qk_var = self.qk_dist_sq_sum / cnt - qk_mean ** 2

        for li in range(self.count.shape[0]):
            for h in range(self.count.shape[1]):
                out[(li, h)] = {
                    "self_attention_score": float(self.self_attn_sum[li, h] / cnt[li, h]),
                    "previous_token_score": float(self.prev_tok_sum[li, h] / cnt[li, h]),
                    "pattern_entropy": float(self.entropy_sum[li, h] / cnt[li, h]),
                    "qk_distance": float(qk_mean[li, h]),
                    "qk_distance_variance": float(max(0.0, qk_var[li, h])),
                    "induction_score": float(self.induction_sum[li, h] / ind_cnt[li, h]),
                    "logit_std": float(self.logit_std_sum[li, h] / cnt[li, h]),
                    "top_logit_margin": float(self.logit_margin_sum[li, h] / cnt[li, h]),
                    "logit_z_score": float(self.logit_z_sum[li, h] / cnt[li, h]),
                    "query_token_entropy": token_entropy(self.q_token_counts[li][h]),
                    "key_token_entropy": token_entropy(self.k_token_counts[li][h]),
                }
        return out


# --- PCA stash ------------------------------------------------------------


class PCAStash:
    """
    Reservoir-sampled buffer of (seq_idx, q_pos, k_pos, Q, K, V, O) per head.
    Vectors are pre-RoPE, post-norm (content vectors without position mixing).
    """

    def __init__(self, n_layers: int, n_heads: int, head_dim: int, cap: int):
        self.cap = cap
        self.seen = np.zeros((n_layers, n_heads), dtype=np.int64)
        key = lambda: {
            "seq_idx": [],
            "q_pos": [],
            "k_pos": [],
            "Q": [],
            "K": [],
            "V": [],
            "O": [],
        }
        self.buf = [[key() for _ in range(n_heads)] for _ in range(n_layers)]
        self._rng = np.random.default_rng(0)

    def offer(self, li, h, seq_idx, q_pos, k_pos, q_vec, k_vec, v_vec, o_vec):
        b = self.buf[li][h]
        n_seen = self.seen[li, h]
        if len(b["seq_idx"]) < self.cap:
            b["seq_idx"].append(seq_idx)
            b["q_pos"].append(q_pos)
            b["k_pos"].append(k_pos)
            b["Q"].append(q_vec)
            b["K"].append(k_vec)
            b["V"].append(v_vec)
            b["O"].append(o_vec)
        else:
            j = self._rng.integers(0, n_seen + 1)
            if j < self.cap:
                b["seq_idx"][j] = seq_idx
                b["q_pos"][j] = q_pos
                b["k_pos"][j] = k_pos
                b["Q"][j] = q_vec
                b["K"][j] = k_vec
                b["V"][j] = v_vec
                b["O"][j] = o_vec
        self.seen[li, h] = n_seen + 1


# --- Pass 1: metrics + max_activation + PCA stash -------------------------


def pass1(gm: GemmaWithHooks, ds, n_sequences: int):
    metrics = MetricAccumulator(gm.n_layers, gm.n_heads)
    stash = PCAStash(gm.n_layers, gm.n_heads, gm.head_dim, PCA_POINTS_PER_HEAD)
    max_act = np.zeros((gm.n_layers, gm.n_heads, n_sequences), dtype=np.float32)
    seq_ids = np.zeros(n_sequences, dtype=np.int64)
    token_lookup: dict[int, list[str]] = {}

    gm.register_hooks()
    try:
        for start in range(0, n_sequences, BATCH_SIZE):
            end = min(start + BATCH_SIZE, n_sequences)
            rows = ds[start:end]
            texts = rows["text"]
            batch_seq_ids = rows["seq_idx"]
            batch = gm.tokenize(texts)
            B, S = batch["input_ids"].shape
            position_ids = torch.arange(S, device=gm.device).unsqueeze(0).expand(B, -1)

            attentions, captured = gm.forward(batch)
            presoftmax = gm.recompute_presoftmax(captured, S, position_ids)

            metrics.update(attentions, presoftmax, batch["input_ids"], batch["attention_mask"])

            seq_lens = batch["attention_mask"].sum(dim=1).cpu().numpy()
            ids_cpu = batch["input_ids"].cpu().numpy()

            # Precompute QKVO once per layer (not per seq×layer).
            qkvo_per_layer = [gm.extract_qkvo(captured, li, S) for li in range(gm.n_layers)]

            # Max-activation + PCA stash candidate per (layer, head, seq) — batched on GPU.
            # Exclude pos-0 by masking row/col 0 to -1. Padding columns/rows are already
            # zero from the causal softmax, so amax over the full S×S is equivalent to
            # amax over the real L×L slice.
            attn_stack = torch.stack(attentions)  # (n_layers, B, H, S, S)
            attn_masked = attn_stack.clone()
            attn_masked[:, :, :, 0, :] = -1.0
            attn_masked[:, :, :, :, 0] = -1.0
            flat = attn_masked.view(gm.n_layers, B, gm.n_heads, S * S)
            top_vals, top_flat = flat.max(dim=-1)  # (n_layers, B, H)
            top_vals_np = top_vals.float().cpu().numpy()
            top_q_np = (top_flat // S).cpu().numpy()
            top_k_np = (top_flat % S).cpu().numpy()

            for b in range(B):
                L = int(seq_lens[b])
                global_idx = start + b
                sid = int(batch_seq_ids[b])
                seq_ids[global_idx] = sid
                if sid not in token_lookup:
                    token_lookup[sid] = [gm.tok.decode([int(t)]) for t in ids_cpu[b, :L]]
                if L < 3:
                    continue

                max_act[:, :, global_idx] = top_vals_np[:, b, :]

                for li in range(gm.n_layers):
                    q_t, k_t, v_t, o_t = qkvo_per_layer[li]
                    for h in range(gm.n_heads):
                        v = top_vals_np[li, b, h]
                        if v < PCA_STASH_THRESHOLD:
                            continue
                        tq = int(top_q_np[li, b, h])
                        tk = int(top_k_np[li, b, h])
                        stash.offer(
                            li, h, sid, tq, tk,
                            q_t[b, h, tq].float().cpu().numpy(),
                            k_t[b, h, tk].float().cpu().numpy(),
                            v_t[b, h, tk].float().cpu().numpy(),
                            o_t[b, h, tq].float().cpu().numpy(),
                        )

            del attn_stack, attn_masked, flat, qkvo_per_layer

            if (start // BATCH_SIZE) % 10 == 0:
                print(f"  pass1: {end}/{n_sequences} sequences", flush=True)
    finally:
        gm.remove_hooks()

    return metrics.finalize(), max_act, seq_ids, stash, token_lookup


# --- Decile selection -----------------------------------------------------


def select_decile_samples(max_act: np.ndarray, seq_ids: np.ndarray) -> dict[tuple[int, int], list[tuple[int, int]]]:
    """
    For each head, sort sequences by max_activation, partition into N_INTERVALS
    buckets, sample SAMPLES_PER_INTERVAL from each.
    Returns {(layer, head): [(global_seq_index, interval), ...]}.
    """
    n_layers, n_heads, n_seq = max_act.shape
    rng = np.random.default_rng(42)
    selections = {}
    for li in range(n_layers):
        for h in range(n_heads):
            order = np.argsort(max_act[li, h])  # ascending
            bucket_size = n_seq // N_INTERVALS
            picks = []
            for interval in range(1, N_INTERVALS + 1):
                lo = (interval - 1) * bucket_size
                hi = interval * bucket_size if interval < N_INTERVALS else n_seq
                bucket = order[lo:hi]
                k = min(SAMPLES_PER_INTERVAL, len(bucket))
                chosen = rng.choice(bucket, size=k, replace=False)
                for idx in chosen:
                    picks.append((int(idx), interval))
            selections[(li, h)] = picks
    return selections


# --- Pass 2: extract attention for selected sequences --------------------


def sparsify_attention(attn: torch.Tensor, seq_len: int, topk: int, min_val: float) -> tuple[list[int], list[float]]:
    """
    Convert dense (S, S) attention to COO: top-k per row, then drop entries < min_val.
    Flat index = q * seq_len + k (per the frontend's sparse.js contract).
    """
    k = min(topk, seq_len)
    vals, cols = attn.topk(k, dim=-1)  # (S, k)
    rows = torch.arange(seq_len, device=attn.device).unsqueeze(1).expand(-1, k)  # (S, k)
    flat_idx = (rows * seq_len + cols).flatten().cpu().numpy()
    flat_val = vals.flatten().float().cpu().numpy().astype(np.float64)
    keep = flat_val >= min_val
    return flat_idx[keep].tolist(), np.round(flat_val[keep], 4).tolist()


def pass2(
    gm: GemmaWithHooks,
    ds,
    selections: dict[tuple[int, int], list[tuple[int, int]]],
    max_act: np.ndarray,
    seq_ids: np.ndarray,
    token_lookup: dict[int, list[str]],
) -> dict[tuple[int, int], list[dict]]:
    # Build union of global indices to re-forward.
    needed_globals = sorted({idx for picks in selections.values() for idx, _ in picks})
    # Invert: for each global idx, which (layer, head, interval) want it.
    wanted: dict[int, list[tuple[int, int, int]]] = defaultdict(list)
    for (li, h), picks in selections.items():
        for idx, interval in picks:
            wanted[idx].append((li, h, interval))

    print(f"  pass2: re-forwarding {len(needed_globals)} unique sequences (union of {sum(len(p) for p in selections.values())} picks)")

    results: dict[tuple[int, int], list[dict]] = {(li, h): [] for li in range(gm.n_layers) for h in range(gm.n_heads)}

    for batch_start in range(0, len(needed_globals), BATCH_SIZE):
        batch_globals = needed_globals[batch_start : batch_start + BATCH_SIZE]
        texts = [ds[g]["text"] for g in batch_globals]
        batch = gm.tokenize(texts)
        B, S = batch["input_ids"].shape
        seq_lens = batch["attention_mask"].sum(dim=1).cpu().numpy()

        with torch.no_grad():
            out = gm.model(**batch, output_attentions=True)

        # Batch-topk all (layer, B, head) slices at once, then a single CPU transfer.
        attn_all = torch.stack(out.attentions)  # (n_layers, B, H, S, S), bf16
        k = min(SPARSE_TOPK_PER_ROW, S)
        top_vals, top_cols = attn_all.topk(k, dim=-1)  # (n_layers, B, H, S, k)
        top_vals_np = np.round(top_vals.float().cpu().numpy().astype(np.float64), 4)
        top_cols_np = top_cols.cpu().numpy()
        del attn_all, top_vals, top_cols

        for b, g in enumerate(batch_globals):
            L = int(seq_lens[b])
            sid = int(seq_ids[g])
            tok_strs = token_lookup[sid]
            q_rows = np.repeat(np.arange(L), k)  # (L*k,) row index for each entry
            for li, h, interval in wanted[g]:
                c = top_cols_np[li, b, h, :L].ravel()          # (L*k,)
                flat_val = top_vals_np[li, b, h, :L].ravel()   # (L*k,)
                flat_idx = q_rows * L + c
                keep = flat_val >= SPARSE_MIN_VALUE
                results[(li, h)].append({
                    "sequence_id": sid,
                    "interval": interval,
                    "tokens": tok_strs,
                    "attention_indices": flat_idx[keep].tolist(),
                    "attention_values": flat_val[keep].tolist(),
                    "seq_len": L,
                    "max_activation": float(max_act[li, h, g]),
                })

        if (batch_start // BATCH_SIZE) % 10 == 0:
            print(f"  pass2: {batch_start + len(batch_globals)}/{len(needed_globals)}", flush=True)

    return results


# --- Derived stats (pure transforms over sampled sequences) ---------------


def compute_qk_distance_histogram(sequences: list[dict]) -> dict:
    dists = []
    for seq in sequences:
        S = seq["seq_len"]
        for idx, val in zip(seq["attention_indices"], seq["attention_values"]):
            q, k = idx // S, idx % S
            if q == 0 or k == 0:
                continue
            dists.append(abs(q - k))
    if not dists:
        return {"bin_edges": [0, 1], "bin_values": [0]}
    dists = np.array(dists)
    max_d = int(dists.max())
    edges = [0] + [2 ** i for i in range(int(math.log2(max_d)) + 2)]
    counts, _ = np.histogram(dists, bins=edges)
    return {"bin_edges": edges, "bin_values": counts.tolist()}


def compute_top_tokens(sequences: list[dict], side: str) -> list[dict]:
    scores: dict[str, float] = defaultdict(float)
    counts: dict[str, int] = defaultdict(int)
    for seq in sequences:
        S = seq["seq_len"]
        toks = seq["tokens"]
        for idx, val in zip(seq["attention_indices"], seq["attention_values"]):
            q, k = idx // S, idx % S
            if q == 0 or k == 0:
                continue
            pos = q if side == "query" else k
            t = toks[pos]
            scores[t] += val
            counts[t] += 1
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])[:50]
    return [{"token": t, "weight": float(s), "count": counts[t]} for t, s in ranked]


def compute_activation_histogram(max_act_slice: np.ndarray) -> dict:
    counts, edges = np.histogram(max_act_slice, bins=30)
    return {"bin_values": counts.tolist(), "bin_edges": edges.tolist()}


# --- PCA / UMAP fitting ---------------------------------------------------


def fit_projection(stash: PCAStash, li: int, h: int, output_dir: Path) -> dict | None:
    b = stash.buf[li][h]
    n = len(b["seq_idx"])
    if n < 10:
        return None

    Q = np.stack(b["Q"])
    K = np.stack(b["K"])
    V = np.stack(b["V"])
    O = np.stack(b["O"])

    pca_models = {}
    pca_coords = {}
    for name, mat in [("Q", Q), ("K", K), ("V", V), ("O", O)]:
        pca = PCA(n_components=3, random_state=0)
        coords = pca.fit_transform(mat)  # (n, 3)
        pca_models[name] = pca
        pca_coords[name] = {
            "d0": [round(float(x), 4) for x in coords[:, 0]],
            "d1": [round(float(x), 4) for x in coords[:, 1]],
            "d2": [round(float(x), 4) for x in coords[:, 2]],
        }

    # Save PCA rotations + means for server.py's project_to_umap.
    rot_path = output_dir / "umap" / f"L{li}H{h}_pca.npz"
    np.savez(
        rot_path,
        Q_components=pca_models["Q"].components_, Q_mean=pca_models["Q"].mean_,
        K_components=pca_models["K"].components_, K_mean=pca_models["K"].mean_,
        V_components=pca_models["V"].components_, V_mean=pca_models["V"].mean_,
        O_components=pca_models["O"].components_, O_mean=pca_models["O"].mean_,
    )

    norms = np.linalg.norm(Q, axis=1).tolist()

    # No "views" key: an empty list is truthy in JS and would shadow the PCA fallback.
    return {
        "seq_idx": b["seq_idx"],
        "top_q": b["q_pos"],
        "top_k": b["k_pos"],
        "norms": norms,
        "pca": pca_coords,
        "clusters": [],
    }


# --- Writers --------------------------------------------------------------


def write_scatter_data(output_dir: Path, metrics_by_head: dict):
    rows = [{"layer": l, "head": h, **m} for (l, h), m in sorted(metrics_by_head.items())]
    (output_dir / "scatter_data.json").write_text(json.dumps(rows))


def write_head_json(output_dir: Path, li: int, h: int, sequences: list[dict], max_act_slice: np.ndarray):
    payload = {
        "sequences": sequences,
        "qk_distance_histogram": compute_qk_distance_histogram(sequences),
        "top_query_tokens": compute_top_tokens(sequences, "query"),
        "top_key_tokens": compute_top_tokens(sequences, "key"),
        "histogram": compute_activation_histogram(max_act_slice),
        "statistics": {
            "n_sequences_scanned": int(len(max_act_slice)),
            "mean_max_activation": float(max_act_slice.mean()),
            "p99_max_activation": float(np.percentile(max_act_slice, 99)),
        },
    }
    (output_dir / "heads" / f"L{li}H{h}.json").write_text(json.dumps(payload))


METRIC_DESCRIPTIONS = {
    "self_attention_score": "Mean attention to self (diagonal). 1.0 = always attends to self.",
    "previous_token_score": "Mean attention to the immediately preceding token.",
    "pattern_entropy": "Mean Shannon entropy of attention rows. High = dispersed attention.",
    "qk_distance": "Mean |q - k| distance weighted by attention mass.",
    "qk_distance_variance": "Variance of attention-weighted q-k distance.",
    "induction_score": "For repeated tokens, attention mass on the position after the previous occurrence.",
    "logit_std": "Standard deviation of pre-softmax QK scores per query.",
    "top_logit_margin": "Gap between top-1 and top-2 pre-softmax scores.",
    "logit_z_score": "(max - mean) / std of pre-softmax scores.",
    "query_token_entropy": "Entropy over token IDs at top-attention query positions. Low = specialized.",
    "key_token_entropy": "Entropy over token IDs at top-attention key positions.",
}


def write_config(output_dir: Path, umap_heads: list[tuple[int, int]]):
    cfg = {
        "model_name": "gemma-3-1b-pt",
        "heads": HEADS_TO_STUDY,
        "n_layers": N_LAYERS,
        "n_heads": N_HEADS,
        "n_intervals": N_INTERVALS,
        "metrics": list(METRIC_DESCRIPTIONS.keys()),
        "metric_descriptions": METRIC_DESCRIPTIONS,
        "head_data_pattern": "L{layer}H{head}.json",
        "has_umap": len(umap_heads) > 0,
        "umap_heads": umap_heads,
        "statistics_display": {
            "n_sequences_scanned": {"label": "Sequences scanned", "format": "integer"},
            "mean_max_activation": {"label": "Mean max activation", "format": "default"},
            "p99_max_activation": {"label": "P99 max activation", "format": "default"},
        },
        "custom_plots": [
            {"key": "qk_distance_histogram", "label": "Q-K distance distribution"},
        ],
        "custom_tables": [
            {"key": "top_query_tokens", "label": "Top query tokens"},
            {"key": "top_key_tokens", "label": "Top key tokens"},
        ],
    }
    (output_dir / "config.json").write_text(json.dumps(cfg, indent=2))


# --- Driver ---------------------------------------------------------------


def main(output_dir: Path, n_sequences: int):
    (output_dir / "heads").mkdir(parents=True, exist_ok=True)
    (output_dir / "umap").mkdir(exist_ok=True)
    (output_dir / "attributions" / "qk").mkdir(parents=True, exist_ok=True)
    (output_dir / "attributions" / "ov").mkdir(exist_ok=True)
    (output_dir / "custom_sequences").mkdir(exist_ok=True)

    print("Loading model + dataset...")
    gm = GemmaWithHooks(MODEL_DIR)
    ds = load_dataset("parquet", data_files=DATASET_GLOB)["train"]
    if BLOCKLIST_SEQ_IDS:
        orig_len = len(ds)
        ds = ds.filter(lambda r: r["seq_idx"] not in BLOCKLIST_SEQ_IDS)
        print(f"  blocklist: filtered {orig_len - len(ds)} sequences")
    print(f"  model: {gm.n_layers} layers × {gm.n_heads} heads, head_dim={gm.head_dim}")
    print(f"  dataset: {len(ds)} rows, using first {n_sequences}")

    t0 = time.perf_counter()
    print(f"\nPass 1: metrics + PCA stash over {n_sequences} sequences...")
    metrics_by_head, max_act, seq_ids, stash, token_lookup = pass1(gm, ds, n_sequences)
    print(f"  done in {time.perf_counter() - t0:.1f}s")

    print("\nDecile selection...")
    selections = select_decile_samples(max_act, seq_ids)

    t1 = time.perf_counter()
    print("\nPass 2: extracting attention for sampled sequences...")
    head_sequences = pass2(gm, ds, selections, max_act, seq_ids, token_lookup)
    print(f"  done in {time.perf_counter() - t1:.1f}s")

    print("\nWriting scatter data...")
    write_scatter_data(output_dir, metrics_by_head)

    print("Writing per-head JSONs...")
    for (li, h), seqs in head_sequences.items():
        write_head_json(output_dir, li, h, seqs, max_act[li, h])

    print("Fitting PCA + writing projection clouds...")
    umap_heads = []
    t2 = time.perf_counter()
    for li in range(gm.n_layers):
        for h in range(gm.n_heads):
            cloud = fit_projection(stash, li, h, output_dir)
            if cloud is not None:
                (output_dir / "umap" / f"L{li}H{h}.json").write_text(json.dumps(cloud))
                umap_heads.append([li, h])
    print(f"  {len(umap_heads)} heads have PCA clouds ({time.perf_counter() - t2:.1f}s)")

    print("Writing token lookup + config...")
    (output_dir / "umap" / "sequences.json").write_text(
        json.dumps({str(k): v for k, v in token_lookup.items()})
    )
    write_config(output_dir, umap_heads)

    (output_dir / "server_config.json").write_text(json.dumps({
        "server_url": "http://localhost:8080",
        "context": {"model_dir": MODEL_DIR, "max_seq_len": MAX_SEQ_LEN},
    }))
    (output_dir / "attributions" / "manifest.json").write_text("{}")

    print(f"\nTotal: {time.perf_counter() - t0:.1f}s")
    print(f"Output: {output_dir}")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--output-dir", type=Path, default=Path("data"))
    p.add_argument("--n-sequences", type=int, default=N_SEQUENCES)
    args = p.parse_args()
    main(args.output_dir, args.n_sequences)
