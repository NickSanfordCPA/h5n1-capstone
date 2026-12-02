"""Collect and compare the local-LLM reads (see local_llm.py, local_llm_worker.py).

    uv run --extra journal python -m h5n1.journal.local_llm_collect pull      # copy answers here
    uv run --extra journal python -m h5n1.journal.local_llm_collect compare   # progress, agreement
    uv run --extra journal python -m h5n1.journal.local_llm_collect final     # needs every post

Prints counts and agreement only, never post text. `final` refuses to write unless both models
have answered every reader-set post. Writes only under data/journal/labels_local/.
"""
from __future__ import annotations

import argparse
import itertools
import json
import subprocess

import pandas as pd

from h5n1.journal.labels import FIELDS, STATES, derive
from h5n1.journal.local_llm import LOC

# Nick, 2026-11-30: above this many full disagreements, use the narrow rule.
THIRD_LIMIT = 10_000
MACHINES = {"cuda1L": ["gemma"], "cuda2L": ["gemma"], "arc3L": ["gemma"],
            "cuda1R": ["qwen", "gemma"], "cuda2R": ["qwen", "gemma"]}
# Whose answer counts when several machines read a post. Fixed before any comparison was run.
PREFER = {"gemma": ["cuda1L", "cuda2L", "cuda2R", "cuda1R", "arc3L"],
          "qwen": ["cuda1R", "cuda2R"]}
COLS = FIELDS[1:]
SCP = r"C:\Windows\System32\OpenSSH\scp.exe"


def pull() -> None:
    """Copy every machine's answers to labels_local/raw/<machine>/<model>/."""
    for m, models in MACHINES.items():
        for model in [*models, "third"]:
            dst = LOC / "raw" / m / model
            dst.mkdir(parents=True, exist_ok=True)
            r = subprocess.run([SCP, "-q", f"{m.lower()}:h5n1-llm/out/{model}/*.jsonl", str(dst)],
                               capture_output=True, text=True)
            if r.returncode and "No such file" not in r.stderr:
                raise SystemExit(f"{m}/{model}: copy failed: {r.stderr.strip()[:200]}")


def normalise(a: pd.DataFrame) -> pd.DataFrame:
    """The cross-field rules of the guide. The untouched answers stay in raw/."""
    a = a.copy()
    no = a["relevant"] == "no"
    for c, v in (("topic", "off_topic"), ("content_class", "other"), ("local_place", "no"),
                 ("illness", "no"), ("place_state", "NONE")):
        a.loc[no, c] = v
    a.loc[a["illness"] == "no", "exclude"] = ""
    a.loc[a["local_place"] == "no", "place_name"] = ""
    return a


def load(model: str) -> pd.DataFrame:
    """Every answer of one model, one row per (id, machine)."""
    chunk_of = pd.read_csv(LOC / "manifest.csv", dtype=str).set_index("id")["chunk"].to_dict()
    version = json.loads((LOC / "prompt.json").read_text(encoding="utf-8"))["version"]
    rows = []
    for m, models in MACHINES.items():
        if model not in models:
            continue
        for f in sorted((LOC / "raw" / m / model).glob("*.jsonl")):
            if f.stem == "pilot":
                continue
            for line in open(f, encoding="utf-8"):
                try:
                    r = json.loads(line)
                except ValueError:
                    continue  # the line being written when the file was copied
                if r["prompt_version"] != version or r["model"] != model:
                    raise SystemExit(f"{f}: unexpected prompt version or model")
                if chunk_of.get(r["id"]) != f.stem:
                    raise SystemExit(f"{f}: an id that is not in this chunk")
                a = r["answer"] or dict.fromkeys(COLS, "")
                rows.append({"id": r["id"], "chunk": f.stem, "machine": m,
                             "backend": r["backend"], "build": r["build"],
                             "failed": r["answer"] is None, **{k: a[k] for k in COLS}})
    d = pd.DataFrame(rows, columns=["id", "chunk", "machine", "backend", "build", "failed"] + COLS)
    if d.duplicated(["id", "machine"]).any():
        raise SystemExit(f"{model}: a machine answered a post twice")
    d["failed"] = d["failed"].astype(bool)
    fixed = normalise(d)
    core = [c for c in COLS if c != "place_name"]
    d["repaired"] = (fixed[core] != d[core]).any(axis=1) & ~d["failed"]
    d.loc[~d["failed"], COLS] = fixed.loc[~d["failed"], COLS]
    us = d["place_state"].isin(STATES)
    # the same definitions as label_funnel.build steps 9-14
    d["sentiment_set"] = (d["relevant"] == "yes") & us
    d["sighting"] = derive(d)["sighting_candidate"] & us
    return d


def final_read(d: pd.DataFrame, model: str) -> pd.DataFrame:
    """One answer per post: the first machine in PREFER that has one; failures never count."""
    order = {m: i for i, m in enumerate(PREFER[model])}
    d = d[~d["failed"]].assign(o=lambda x: x["machine"].map(order))
    return d.sort_values(["id", "o"]).drop_duplicates("id").drop(columns="o").set_index("id")


def differences(a: pd.DataFrame, b: pd.DataFrame) -> pd.DataFrame:
    """`full`: any analysis field differs, as in the original protocol. `narrow`: the sighting
    answer differs, or the post enters or leaves the sentiment set, or both put it in the set but
    under different states (which moves it to another state-week)."""
    d = pd.DataFrame({c: a[c].astype(str) != b[c].astype(str)
                      for c in ["relevant", "content_class", "place_state"]})
    d["cand"] = derive(a)["sighting_candidate"] != derive(b)["sighting_candidate"]
    d["full"] = d.any(axis=1)
    d["sighting"] = a["sighting"] != b["sighting"]
    d["in_out"] = a["sentiment_set"] != b["sentiment_set"]
    d["state"] = a["sentiment_set"] & b["sentiment_set"] & (a["place_state"] != b["place_state"])
    d["narrow"] = d[["sighting", "in_out", "state"]].any(axis=1)
    return d


def wilson(k: int, n: int) -> tuple[float, float]:
    z, p = 1.96, k / n
    c, h = p + z * z / (2 * n), z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5)
    return (c - h) / (1 + z * z / n), (c + h) / (1 + z * z / n)


def compare(final: bool) -> None:
    from sklearn.metrics import cohen_kappa_score

    man = pd.read_csv(LOC / "manifest.csv", dtype=str)
    raw = {m: load(m) for m in PREFER}
    fin = {m: final_read(d, m) for m, d in raw.items()}
    for m, d in raw.items():
        print(f"{m}: {len(fin[m]):,} of {len(man):,} posts answered; failed answers "
              f"{int(d['failed'].sum())}; repaired by a guide rule {int(d['repaired'].sum())}")
        print("   ", d.groupby("machine").size().to_dict())
    print("\nMachines against each other on the overlap sample:")
    for m, d in raw.items():
        o = d[(d["chunk"] == "overlap") & ~d["failed"]]
        have = [z for z in PREFER[m] if z in set(o["machine"])]
        for x, y in itertools.combinations(have, 2):
            a, b = (o[o["machine"] == z].set_index("id") for z in (x, y))
            ids = a.index.intersection(b.index)
            if len(ids):
                e = differences(a.loc[ids], b.loc[ids])
                print(f"  {m:6s} {x} v {y}: n={len(ids)}, full differ {e['full'].mean():.1%}, "
                      f"narrow differ {e['narrow'].mean():.1%}")
    ids = fin["gemma"].index.intersection(fin["qwen"].index)
    if not len(ids):
        raise SystemExit("no post has both reads yet")
    a, b = fin["gemma"].loc[ids], fin["qwen"].loc[ids]
    e = differences(a, b)
    print(f"\nGemma v Qwen on {len(ids):,} posts read by both "
          f"({(a['chunk'] == 'overlap').sum()} overlap):")
    for c in ["relevant", "topic", "content_class", "local_place", "illness", "exclude",
              "place_state", "sighting", "sentiment_set"]:
        x, y = a[c].astype(str), b[c].astype(str)
        k = cohen_kappa_score(x, y) if x.nunique() > 1 or y.nunique() > 1 else float("nan")
        print(f"  {c:14s} agreement {(x == y).mean():.3f}  kappa {k:.3f}")
    for c in ["full", "narrow", "sighting", "in_out", "state"]:
        k = int(e[c].sum())
        lo, hi = wilson(k, len(e))
        print(f"  {c:9s} differ: {k:,} ({k / len(e):.1%}; 95% {lo:.1%}-{hi:.1%}) -> all posts "
              f"{k / len(e) * len(man):,.0f} ({lo * len(man):,.0f}-{hi * len(man):,.0f})")
    plat = pd.Series(ids.str[0], index=ids)
    print(e.groupby(plat)[["full", "narrow"]].agg(["size", "mean"]).round(3).to_string())
    print("sightings: gemma", int(a["sighting"].sum()), "qwen", int(b["sighting"].sum()),
          "both", int((a["sighting"] & b["sighting"]).sum()))
    print("sentiment set: gemma", int(a["sentiment_set"].sum()), "qwen",
          int(b["sentiment_set"].sum()))
    if not final:
        return
    for m in PREFER:
        if set(fin[m].index) != set(man["id"]):
            raise SystemExit(f"{m}: posts are missing; nothing written")
    use = "full" if int(e["full"].sum()) <= THIRD_LIMIT else "narrow"
    for m in PREFER:
        fin[m].reset_index().to_parquet(LOC / f"read_{m}.parquet", index=False)
        raw[m].to_parquet(LOC / f"answers_{m}.parquet", index=False)
    e.assign(third_read=e[use]).reset_index().to_parquet(LOC / "compare.parquet", index=False)
    print(f"\nThird-read rule: {use} ({int(e[use].sum()):,} posts). Wrote read_*, answers_* and "
          f"compare.parquet in {LOC}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("step", choices=["pull", "compare", "final"])
    step = ap.parse_args().step
    if step == "pull":
        pull()
    else:
        compare(step == "final")
