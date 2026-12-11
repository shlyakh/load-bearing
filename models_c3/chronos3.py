"""Chronos-3 through the direct adapter, with and without temperature (protocol-v1).

    uv run --project models_c3 python models_c3/chronos3.py small gate
    uv run --project models_c3 python models_c3/chronos3.py small scored
    uv run --project models_c3 python models_c3/chronos3.py base gate --device mps

Own environment: chronos-forecasting 3 needs transformers 5, which the Chronos-2
environment (models/) cannot take. Reads only data/model_inputs/<set>.parquet, which the
harness writes. The harness owns the cutoffs: this script loops over the cutoffs in that
file and calls the model once per cutoff (both zones in one call, no cross-learning).

Settings, fixed on 2026-12-11 before any scored run and not tuned; the same as the
Chronos-2 adapter (models/chronos2.py):
  context 2,048 hours; temperature as past and known-future covariate; no cross-learning;
  point forecast = median; quantiles 0.1 / 0.5 / 0.9; library defaults otherwise
  (including trend_differencing); no text input (the text path needs a Bedrock
  translator); CPU unless --device is given.
Rows written: chronos3_<size>_temperature (both regimes) and chronos3_<size> (no weather,
identical in both regimes). Secondary rows (CLAUDE.md rule 11; DEVIATIONS.md 2026-12-11).

--device mps is allowed only after one gate window matches the CPU output
(`--compare-mps`); the result is printed, and the device is recorded in every row.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from importlib.metadata import version
from pathlib import Path

import numpy as np
import pandas as pd
from chronos import Chronos3Pipeline

ROOT = Path(__file__).resolve().parent.parent
REPOS = {s: f"amazon/chronos-3-{s}" for s in ("tiny", "mini", "small", "base", "large")}
CONTEXT_HOURS = 2048
QUANTILES = [0.1, 0.5, 0.9]
KEEP = [
    "model",
    "unique_id",
    "regime",
    "cutoff",
    "ds",
    "y_hat",
    "q10",
    "q90",
    "runtime_s",
    "git_commit",
    "protocol_version",
    "weather",
    "weights_revision",
    "weights_date",
    "context_hours",
    "library",
    "device",
]


def git(*a: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *a], cwd=ROOT, capture_output=True, text=True)


def git_commit() -> str:
    dirty = "-dirty" if git("status", "--porcelain", "--untracked-files=no").stdout.strip() else ""
    return git("rev-parse", "--short", "HEAD").stdout.strip() + dirty


def load(size: str, device: str) -> tuple[Chronos3Pipeline, dict]:
    repo = REPOS[size]
    pin = json.loads((ROOT / "models" / "pins.json").read_text())[repo]
    pipe = Chronos3Pipeline.from_pretrained(
        repo, revision=pin["revision"], cache_dir=ROOT / "models_cache", device_map=device
    )
    return pipe, pin


def predict(pipe, win: pd.DataFrame, use_temperature: bool) -> tuple[pd.DataFrame, float]:
    """One call for both zones of one regime and cutoff. Context: the last CONTEXT_HOURS
    rows up to the cutoff (y and temperature); future: the 168 horizon rows (temperature
    only, never y)."""
    hist = win[~win["is_horizon"]].groupby("unique_id").tail(CONTEXT_HOURS)
    fut = win[win["is_horizon"]]
    cols = ["unique_id", "ds_naive", "y"] + (["T"] if use_temperature else [])
    t0 = time.perf_counter()
    pred = pipe.predict_df(
        hist[cols],
        future_df=fut[["unique_id", "ds_naive", "T"]] if use_temperature else None,
        id_column="unique_id",
        timestamp_column="ds_naive",
        target="y",
        prediction_length=168,
        quantile_levels=QUANTILES,
        cross_learning=False,
    )
    runtime = (time.perf_counter() - t0) / win["unique_id"].nunique()
    out = fut[["unique_id", "ds", "ds_naive"]].merge(pred, on=["unique_id", "ds_naive"])
    assert len(out) == len(fut), "forecast timestamps do not match the horizon"
    assert np.isfinite(out[["0.1", "0.5", "0.9"]].to_numpy()).all(), "non-finite forecast"
    return out, runtime


def inputs_for(which: str) -> pd.DataFrame:
    inputs = pd.read_parquet(ROOT / "data" / "model_inputs" / f"{which}.parquet")
    inputs["ds_naive"] = inputs["ds"].dt.tz_localize(None)  # UTC wall time for the library
    return inputs


def compare_mps(size: str) -> None:
    """One gate window (first cutoff, forecast regime, with temperature) on CPU and MPS."""
    inputs = inputs_for("gate")
    first = sorted(inputs["cutoff"].unique())[0]
    win = inputs[(inputs["cutoff"] == first) & (inputs["regime"] == "forecast")]
    outs = {d: predict(load(size, d)[0], win, True)[0]["0.5"].to_numpy() for d in ("cpu", "mps")}
    diff = np.abs(outs["cpu"] - outs["mps"])
    rel = float(np.max(diff / np.abs(outs["cpu"])))
    print(f"max abs diff {diff.max():.3f} MW, max relative diff {rel:.2e}")
    print("MATCH" if rel < 1e-3 else "DIFFERENT: use CPU")


def main() -> None:
    args = sys.argv[1:]
    if len(args) == 2 and args[1] == "--compare-mps" and args[0] in REPOS:
        compare_mps(args[0])
        return
    device = "cpu"
    if "--device" in args:
        i = args.index("--device")
        device = args[i + 1]
        args = args[:i] + args[i + 2 :]
    if len(args) != 2 or args[0] not in REPOS or args[1] not in ("gate", "scored"):
        sys.exit(__doc__)
    size, which = args
    names = (f"chronos3_{size}_temperature", f"chronos3_{size}")
    base = ROOT / "results" if which == "scored" else ROOT / "results" / which
    commit = git_commit()
    if which == "scored":
        if git("diff", "--quiet", "protocol-v1", "--", "protocol.yaml").returncode != 0:
            sys.exit("protocol.yaml differs from the protocol-v1 tag; refusing to score")
        if commit.endswith("-dirty"):
            sys.exit("commit the code before a scored run")
        for n in names:
            if (base / "forecasts" / f"{n}.parquet").exists():
                sys.exit(f"scored {n} forecasts exist: the scored set is run once")
    pipe, pin = load(size, device)
    inputs = inputs_for(which)

    rows = {n: [] for n in names}
    cutoffs = sorted(inputs["cutoff"].unique())
    for i, cutoff in enumerate(cutoffs):
        at = inputs[inputs["cutoff"] == cutoff]
        for regime, win in at.groupby("regime"):
            out, rt = predict(pipe, win, use_temperature=True)
            rows[names[0]].append(out.assign(regime=regime, cutoff=cutoff, runtime_s=rt))
        # No weather: the inputs are the same in both regimes, so predict once.
        out, rt = predict(pipe, at[at["regime"] == "oracle"], use_temperature=False)
        for regime in sorted(at["regime"].unique()):
            rows[names[1]].append(out.assign(regime=regime, cutoff=cutoff, runtime_s=rt))
        if (i + 1) % 10 == 0 or i + 1 == len(cutoffs):
            print(f"{i + 1}/{len(cutoffs)} cutoffs", flush=True)

    (base / "forecasts").mkdir(parents=True, exist_ok=True)
    for name, parts in rows.items():
        df = pd.concat(parts, ignore_index=True)
        df = df.rename(columns={"0.5": "y_hat", "0.1": "q10", "0.9": "q90"})
        df["model"] = name
        df["weather"] = "temperature" if "temperature" in name else "none"
        df["git_commit"] = commit
        df["protocol_version"] = "protocol-v1"
        df["weights_revision"] = pin["revision"]
        df["weights_date"] = pin["weights_date"]
        df["context_hours"] = CONTEXT_HOURS
        df["library"] = f"chronos-forecasting {version('chronos-forecasting')}"
        df["device"] = device
        df[KEEP].to_parquet(base / "forecasts" / f"{name}.parquet", index=False)
        print(name, len(df), "rows, mean runtime per series", round(df["runtime_s"].mean(), 2), "s")


if __name__ == "__main__":
    main()
