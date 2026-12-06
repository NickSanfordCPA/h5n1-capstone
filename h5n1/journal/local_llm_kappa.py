"""Human-code check of the local-LLM labels: the same posts, weights and statistics as the
primary scope of kappa.py (posts still in the reader set, not re-read, weighted to it).

    uv run --extra journal python -m h5n1.journal.local_llm_kappa selftest  # Claude labels only
    uv run --extra journal python -m h5n1.journal.local_llm_kappa check     # after the merge

check compares four sets of labels with the coders' majority: Claude's (the ones in use), Gemma
alone, Qwen alone and the merged local labels. It also gives each local set minus Claude on the
same posts, with a paired bootstrap.
It refuses to run before local_llm_third merge, so the coded posts cannot steer any setting.

The sample's strata come from Claude's labels, so the weights are exact for the design whichever
labels are compared, but the sample was drawn to be informative about Claude's mistakes: 60 posts
are ones Claude's own two reads disagreed on. Read-only on the database; never reads post text
from the workbooks (it uses the code CSVs); prints counts only. Writes only
data/journal/labels_local/human_check*.csv. Nothing under docs/ or in the manuscript changes.
"""
from __future__ import annotations

import argparse
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd

from h5n1.journal import kappa as K
from h5n1.journal.labels import STATES, derive
from h5n1.journal.local_llm import LOC

FIELDS = ["relevant", "content_class", "sick_dead_local", "sighting"]
YES_NO = ["relevant", "sick_dead_local", "sighting"]


def human() -> pd.DataFrame:
    """Majority of the three coders per item, from the code CSVs in docs/journal_rebuild/coding."""
    books = {}
    for c in K.CODERS:
        b = pd.read_csv(K.CODING / f"codes_{c}_posts.csv", dtype=str, keep_default_na=False)
        for f in ("relevant", "sick_dead_local", "content_class"):
            if not b[f].isin(K.POST_FIELDS[f]).all():
                raise SystemExit(f"{c}: blank or invalid {f}")
        b = b.set_index("item")
        b["sighting"] = ((b["sick_dead_local"] == "yes")
                         & b["content_class"].isin(["wildlife_report", "first_hand"])
                         ).map({True: "yes", False: "no"})
        books[c] = b
    idx = books[K.CODERS[0]].index
    if any(set(b.index) != set(idx) or b.index.has_duplicates for b in books.values()):
        raise SystemExit("the three coders' items differ")
    return pd.DataFrame({f: K.majority(pd.DataFrame({c: b.loc[idx, f] for c, b in books.items()}))
                         for f in FIELDS}, index=idx)


def primary() -> pd.DataFrame:
    """kappa.py's primary scope. retained() also rewrites a CSV under docs/; send it elsewhere."""
    keep = K.CODING
    with tempfile.TemporaryDirectory() as t:
        K.CODING = Path(t)
        try:
            cur = K.retained(verbose=False)
        finally:
            K.CODING = keep
    c = cur[cur["in_corpus"] & ~cur["reread"] & (cur["cur_geo_state"] == cur["geo_state"])]
    return pd.DataFrame({
        "id": c["platform"].str[0] + c["post_id"].astype(str), "platform": c["platform"],
        "lang": c["lang"], "stratum": c["cur_stratum"], "weight": c["cur_weight"],
        "claude_relevant": c["cur_relevant"], "claude_content_class": c["cur_content_class"],
        "claude_sick_dead_local": yn(c["cur_llm_sick_dead_local"].astype(bool)),
        "claude_sighting": yn(c["cur_llm_sighting"].astype(bool))}, index=c.index)


def yn(s: pd.Series) -> pd.Series:
    return s.map({True: "yes", False: "no"})


def four(x: pd.DataFrame, pre: str) -> pd.DataFrame:
    """The four checked fields from one set of raw label columns (same definitions as kappa.py)."""
    d = x[[f"{pre}{c}" for c in ("relevant", "content_class", "local_place", "illness", "exclude",
                                 "place_state")]].copy()
    d.columns = ["relevant", "content_class", "local_place", "illness", "exclude", "place_state"]
    sick = (d["illness"] == "yes") & (d["local_place"] == "yes") & (d["exclude"] == "")
    sight = derive(d)["sighting_candidate"] & d["place_state"].isin(STATES)
    return pd.DataFrame({"relevant": d["relevant"], "content_class": d["content_class"],
                         "sick_dead_local": yn(sick), "sighting": yn(sight)})


def stats(h, m, w) -> dict:
    out = {"kappa": K.kappa(h, m, w), "agreement": float(np.average(h == m, weights=w))}
    if set(h) | set(m) <= {"yes", "no"}:
        hit = (h == "yes") & (m == "yes")
        for k, base in (("sensitivity", h == "yes"), ("ppv", m == "yes")):
            out[k] = float(w[hit].sum() / w[base].sum()) if base.any() else np.nan
    return out


def compare(d: pd.DataFrame, sets: list, n_boot: int = K.N_BOOT) -> pd.DataFrame:
    """One resampling of posts within the sampling cells serves every set, so each local set
    minus Claude is a paired comparison."""
    rows = []
    for f in FIELDS:
        x = d[d[f"human_{f}"].notna()].reset_index(drop=True)
        rng = np.random.default_rng(K.SEED)
        cells = [g.index.to_numpy() for _, g in x.groupby(["stratum", "platform", "lang"])]
        h, w = x[f"human_{f}"].to_numpy(dtype=object), x["weight"].to_numpy(dtype=float)
        m = {s: x[f"{s}_{f}"].to_numpy(dtype=object) for s in sets}
        point = {s: stats(h, m[s], w) for s in sets}
        draws = {s: [] for s in sets}
        for _ in range(n_boot):
            ix = np.concatenate([rng.choice(c, len(c)) for c in cells])
            for s in sets:
                draws[s].append(stats(h[ix], m[s][ix], w[ix]))
        draws = {s: pd.DataFrame(v) for s, v in draws.items()}
        measures = list(point[sets[0]]) if f in YES_NO else ["kappa", "agreement"]
        for s in sets:
            for k in measures:
                lo, hi = np.nanpercentile(draws[s][k], [2.5, 97.5])
                r = {"labels": s, "field": f, "measure": k, "n": len(x), "value": point[s][k],
                     "lo": lo, "hi": hi}
                if k in ("sensitivity", "ppv"):
                    r["n_base"] = int(((h if k == "sensitivity" else m[s]) == "yes").sum())
                if s != "claude" and "claude" in sets:
                    df = draws[s][k] - draws["claude"][k]
                    lo, hi = np.nanpercentile(df, [2.5, 97.5])
                    r |= {"minus_claude": point[s][k] - point["claude"][k], "diff_lo": lo,
                          "diff_hi": hi}
                rows.append(r)
    return pd.DataFrame(rows)


def assemble() -> pd.DataFrame:
    d, h = primary(), human()
    return d.join(h.add_prefix("human_").loc[d.index])


def selftest() -> None:
    """Claude's labels through this code must give the published primary kappas, and labels equal
    to the majority must give 1."""
    d = assemble()
    want = pd.read_csv(K.CODING / "agreement_with_readers.csv")
    want = want[want["scope"] == "current reader set, weighted"].set_index("field")
    r = compare(d, ["claude"], 5).set_index(["field", "measure"])["value"]
    bad = 0
    for f in FIELDS:
        for k, col in (("kappa", "kappa_weighted"), ("agreement", "agreement_weighted"),
                       ("sensitivity", "sensitivity"), ("ppv", "ppv")):
            if (f, k) in r.index:
                ok = abs(r[f, k] - want.at[f, col]) < 1e-9
                bad += not ok
                print(f"  {f:16s} {k:12s} here {r[f, k]:.6f} published {want.at[f, col]:.6f} "
                      f"{'ok' if ok else 'DIFFERENT'}")
    for f in FIELDS:
        d[f"perfect_{f}"] = d[f"human_{f}"]
    p = compare(d, ["claude", "perfect"], 5)
    p = p[p["labels"] == "perfect"]
    bad += int((p["value"] - 1).abs().gt(1e-9).sum())
    if bad:
        raise SystemExit(f"{bad} checks failed")
    print(f"self-test passed ({len(d)} posts)")


def check() -> None:
    f = LOC / "merged_local.parquet"
    if not f.exists():
        raise SystemExit("no merged_local.parquet: run only after local_llm_third merge")
    out = LOC / "human_check.csv"
    if out.exists():
        raise SystemExit(f"already run: {out}")
    m = pd.read_parquet(f).set_index("id")
    d = assemble()
    if not set(d["id"]) <= set(m.index):
        raise SystemExit("a coded post has no local label")
    x = m.loc[d["id"]]
    for s, pre in (("gemma", "gemma_"), ("qwen", "qwen_"), ("merged", "")):
        for c, v in four(x, pre).items():
            d[f"{s}_{c}"] = v.to_numpy()
    src = x["label_source"].value_counts()
    print("coded posts by how the merged label was reached:", src.to_dict())
    r = compare(d, ["claude", "gemma", "qwen", "merged"])
    r.to_csv(out, index=False)
    # the same on each platform
    parts = [compare(g, ["claude", "gemma", "qwen", "merged"]).assign(platform=p)
             for p, g in d.groupby("platform")]
    pd.concat(parts).to_csv(LOC / "human_check_by_platform.csv", index=False)
    pd.set_option("display.width", 220, "display.max_rows", 300)
    print(r.round(3).to_string(index=False))
    print(f"wrote {out}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("step", choices=["selftest", "check"])
    {"selftest": selftest, "check": check}[ap.parse_args().step]()
