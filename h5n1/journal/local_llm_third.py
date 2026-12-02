"""Third read of the local-LLM rescoring: issue tasks, then merge.

    uv run --extra journal python -m h5n1.journal.local_llm_third prompt   # both prompts
    uv run --extra journal python -m h5n1.journal.local_llm_third test     # draw the 40 posts
    uv run --extra journal python -m h5n1.journal.local_llm_third decide   # apply the 90% rule
    uv run --extra journal python -m h5n1.journal.local_llm_third tasks    # issue what is ready
    uv run --extra journal python -m h5n1.journal.local_llm_third tasks --final
    uv run --extra journal python -m h5n1.journal.local_llm_third merge

Rule (Nick, 2026-11-30): every post whose reads differ on an analysis field gets a third read; if
there are more than 10,000 of those, only posts where the difference changes the sighting answer
or the sentiment set (or its state). A narrow post needs the third read under either rule, so
`tasks` issues narrow posts as soon as both reads exist. `tasks --final` (after
local_llm_collect final) adds the rest if the full rule won. Reads are shown shuffled and unnamed.

merge, per post: reads agree on the analysis fields -> Gemma's row; third read -> that whole row;
otherwise (a full-rule difference the narrow rule skips, or a failed third read) -> Gemma's row,
flagged. Writes only files under data/journal/labels_local/, never a table or an older label.
"""
from __future__ import annotations

import argparse
import hashlib
import json

import pandas as pd

from h5n1.journal.labels import STATES, derive
from h5n1.journal.local_llm import LOC, build_prompt
from h5n1.journal.local_llm_collect import COLS, differences, final_read, load, normalise
from h5n1.journal.localdb import DATA_DIR

CHUNK = {"short": 100, "think": 12}  # thinking is about ten times slower
KEY = LOC / "third_key.csv"      # every issued post: chunk, mode, which model was read_1, answers
DECISION = LOC / "third_decision.json"
N_TEST, NEED = 40, 36            # fixed 2026-11-30, before the test: at least 90% agree -> B
TASK3 = """

## Third read

Two independent readers labelled this post and differ on at least one field that matters. You are
given the post and their answers as `read_1` and `read_2`; their order was shuffled, so neither is
more trustworthy. Decide every field yourself by applying the guide to the text. The answers are
evidence, not a menu: usually one of them is right on each field, but if the guide gives a third
answer, give that. Do not default to either reader.
"""
SHORT = """
Before the eight fields, fill `rationale`: in at most 60 words, name the fields on which the two
reads differ and, for each, the rule of the guide that decides it. Then give the eight fields.
"""


def prompt() -> None:
    for mode in ("short", "think"):
        p = build_prompt()
        p["system"] += TASK3 + (SHORT if mode == "short" else "")
        if mode == "short":   # first in the schema, so it is written before the labels
            s = p["schema"]
            s["properties"] = {"rationale": {"type": "string", "maxLength": 600},
                               **s["properties"]}
            s["required"] = ["rationale", *s["required"]]
        p["version"] = f"third-{mode}-" + hashlib.sha256(
            (p["system"] + json.dumps(p["schema"])).encode()).hexdigest()[:12]
        (LOC / f"prompt_third_{mode}.json").write_text(json.dumps(p, ensure_ascii=False),
                                                       encoding="utf-8")
        print(p["version"])


def post_text() -> dict:
    text = {}
    for f in sorted((LOC / "chunks").glob("*.jsonl")):
        if f.stem == "overlap" or (f.stem[0] == "c" and f.stem[1:].isdigit()):
            for line in open(f, encoding="utf-8"):
                r = json.loads(line)
                text[r["id"]] = r
    return text


def write_tasks(name: str, ids: list, g: pd.DataFrame, q: pd.DataFrame, text: dict) -> list:
    rows = []
    with open(LOC / "chunks" / f"{name}.jsonl", "w", encoding="utf-8") as fh:
        for i in ids:
            # a coin flip fixed by the id, so a rerun shows the same order
            first = "gemma" if hashlib.sha256(i.encode()).digest()[0] % 2 else "qwen"
            second = "qwen" if first == "gemma" else "gemma"
            a = {m: {c: d.at[i, c] for c in COLS} for m, d in (("gemma", g), ("qwen", q))}
            fh.write(json.dumps({**text[i], "read_1": a[first], "read_2": a[second]},
                                ensure_ascii=False) + "\n")
            rows.append({"id": i, "chunk": name, "read_1": first, "gemma": sig(g.loc[i]),
                         "qwen": sig(q.loc[i])})
    return rows


def coded_ids() -> set:
    k = pd.read_parquet(DATA_DIR / "coding" / "sample_key.parquet")
    return set(k["platform"].str[0] + k["post_id"].astype(str))


def test_tasks() -> None:
    """40 random posts whose reads differ on the sighting answer; human-coded posts left out."""
    if (LOC / "chunks" / "test40.jsonl").exists():
        raise SystemExit("the test sample is already drawn")
    g, q = final_read(load("gemma"), "gemma"), final_read(load("qwen"), "qwen")
    ids = g.index.intersection(q.index)
    e = differences(g.loc[ids], q.loc[ids])
    coded = coded_ids()
    pool = sorted(i for i in e.index[e["sighting"]] if i not in coded)
    if len(pool) < N_TEST:
        raise SystemExit(f"only {len(pool)} eligible posts so far")
    pick = pd.Series(pool).sample(N_TEST, random_state=20261130).tolist()
    write_tasks("test40", pick, g, q, post_text())
    print(f"test40 drawn from {len(pool)} eligible posts")


def answers(arm: str) -> pd.DataFrame:
    version = json.loads((LOC / f"prompt_third_{arm}.json").read_text(encoding="utf-8"))["version"]
    rows = []
    for line in open(LOC / "raw" / f"test_{arm}" / "test40.jsonl", encoding="utf-8"):
        r = json.loads(line)
        if r["prompt_version"] != version:
            raise SystemExit(f"{arm}: unexpected prompt version")
        rows.append({**{c: (r["answer"] or {}).get(c, "") for c in COLS}, "id": r["id"],
                     "ok": r["answer"] is not None, "sec": r.get("sec"),
                     "tokens": r.get("predicted_n")})
    d = pd.DataFrame(rows).set_index("id")
    if len(d) != N_TEST or d.index.has_duplicates:
        raise SystemExit(f"{arm}: {len(d)} answers, expected {N_TEST}")
    d = normalise(d)
    d["sighting"] = derive(d)["sighting_candidate"] & d["place_state"].isin(STATES)
    return d


def decide() -> None:
    """The rule: the arms agree on the sighting answer for at least 36 of 40 -> short for all;
    otherwise thinking (4,000 tokens) for sighting differences and short for the rest. A post that
    either arm failed to answer counts as a disagreement."""
    if DECISION.exists():
        raise SystemExit(f"already decided: {DECISION.read_text()}")
    b = answers("short")
    t = answers("think").loc[b.index]
    same = (b["sighting"] == t["sighting"]) & b["ok"] & t["ok"]
    for nm, d in (("short", b), ("think", t)):
        x = d["tokens"].dropna()
        print(f"{nm}: answered {int(d['ok'].sum())}, sightings {int(d['sighting'].sum())}, tokens "
              f"median {x.median():.0f} p90 {x.quantile(.9):.0f} max {x.max():.0f}, at 4,000 or "
              f"more {int((x >= 4000).sum())}, sec median {d['sec'].median():.0f}")
    for c in [c for c in COLS if c != "place_name"]:
        print(f"  same {c}: {int((b[c] == t[c]).sum())} of {N_TEST}")
    n = int(same.sum())
    choice = "B" if n >= NEED else "C"
    print(f"sighting answer the same on {n} of {N_TEST}; rule needs {NEED} -> option {choice}")
    DECISION.write_text(json.dumps({"choice": choice, "same": n, "n": N_TEST, "need": NEED}))


def sig(r: pd.Series) -> str:
    return json.dumps([r[c] for c in COLS], ensure_ascii=False)


def tasks(final: bool) -> None:
    if not DECISION.exists():
        raise SystemExit("no decision yet; run the 40-post test and `decide` first")
    choice = json.loads(DECISION.read_text())["choice"]
    g, q = final_read(load("gemma"), "gemma"), final_read(load("qwen"), "qwen")
    ids = g.index.intersection(q.index)
    e = differences(g.loc[ids], q.loc[ids])
    if final:
        c = pd.read_parquet(LOC / "compare.parquet").set_index("id")
        want = list(c.index[c["third_read"]])
    else:
        want = list(e.index[e["narrow"]])
    old = (pd.read_csv(KEY, dtype=str, keep_default_na=False) if KEY.exists()
           else pd.DataFrame(columns=["id", "chunk", "read_1", "gemma", "qwen", "mode"]))
    seen = set(old["id"])
    new = pd.Series([i for i in want if i not in seen], dtype=str)
    new = new.sample(frac=1, random_state=20261130 + len(old)).tolist()
    text, rows = post_text(), []
    for mode, pre in (("think", "s"), ("short", "t")):
        part = [i for i in new
                if (choice == "C" and bool(e.at[i, "sighting"])) == (mode == "think")]
        start = 1 + max((int(x[1:]) for x in old.loc[old["mode"] == mode, "chunk"]), default=-1)
        size = CHUNK[mode]
        for n in range(0, len(part), size):
            got = write_tasks(f"{pre}{start + n // size:04d}", part[n:n + size], g, q, text)
            rows += [{**x, "mode": mode} for x in got]
        print(f"{mode}: issued {len(part):,} posts")
    pd.concat([old, pd.DataFrame(rows, columns=old.columns)], ignore_index=True).to_csv(
        KEY, index=False)
    print(f"{len(old) + len(rows):,} issued in all")


def load_third() -> pd.DataFrame:
    version = {m: json.loads((LOC / f"prompt_third_{m}.json").read_text(encoding="utf-8"))["version"]
               for m in ("short", "think")}
    key = pd.read_csv(KEY, dtype=str, keep_default_na=False).set_index("id")
    rows = []
    for f in sorted((LOC / "raw").glob("*/third/[st]*.jsonl")):
        for line in open(f, encoding="utf-8"):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if key["chunk"].get(r["id"]) != f.stem \
                    or r["prompt_version"] != version[key.at[r["id"], "mode"]]:
                raise SystemExit(f"{f}: unexpected prompt version or id")
            if r["answer"] is not None:
                rows.append({"id": r["id"], "machine": r["machine"],
                             **{c: r["answer"][c] for c in COLS}})
    d = pd.DataFrame(rows, columns=["id", "machine"] + COLS)
    if d["id"].duplicated().any():
        raise SystemExit("a post has two third reads")
    return normalise(d).set_index("id")


def merge() -> None:
    g = pd.read_parquet(LOC / "read_gemma.parquet").set_index("id")
    q = pd.read_parquet(LOC / "read_qwen.parquet").set_index("id").loc[g.index]
    c = pd.read_parquet(LOC / "compare.parquet").set_index("id").loc[g.index]
    key = pd.read_csv(KEY, dtype=str, keep_default_na=False).set_index("id")
    if not set(c.index[c["third_read"]]) <= set(key.index):
        raise SystemExit("a post that needs a third read was never issued; run tasks --final")
    for m, d in (("gemma", g), ("qwen", q)):
        if any(sig(d.loc[i]) != key.at[i, m] for i in key.index):
            raise SystemExit(f"{m}: a read changed after its third-read task was issued")
    t = load_third()
    out = g[COLS].copy()
    out["label_source"] = "reads_agree"
    out.loc[c["full"], "label_source"] = "gemma_not_third_read"
    out.loc[c["third_read"], "label_source"] = "gemma_third_read_failed"
    use = t.index.intersection(c.index[c["third_read"]])
    out.loc[use, COLS] = t.loc[use, COLS]
    out.loc[use, "label_source"] = "third_read"
    us = out["place_state"].isin(STATES)
    out["sentiment_set"] = (out["relevant"] == "yes") & us
    out["sighting"] = derive(out)["sighting_candidate"] & us
    for c_ in COLS:
        out[f"gemma_{c_}"], out[f"qwen_{c_}"] = g[c_], q[c_]
        out[f"third_{c_}"] = t[c_].reindex(out.index)
    out["read_1"] = key["read_1"].reindex(out.index)
    out["platform"] = out.index.str[0].map({"m": "meta", "x": "x"})
    out["post_id"] = out.index.str[1:]
    out.reset_index().to_parquet(LOC / "merged_local.parquet", index=False)
    print(pd.crosstab(out["platform"], out["label_source"], margins=True).to_string())
    d = {m: differences(out.loc[use], x.loc[use])["narrow"] for m, x in (("gemma", g), ("qwen", q))}
    print("third read sides with (narrow fields): gemma", int((~d["gemma"]).sum()),
          "qwen", int((~d["qwen"]).sum()), "neither", int((d["gemma"] & d["qwen"]).sum()))
    first = key.loc[use, "read_1"].map(lambda m: m)
    sides = pd.Series([not d[m].at[i] for i, m in first.items()], index=use)
    print(f"sides with the read shown first: {sides.mean():.1%} (position check)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("step", choices=["prompt", "test", "decide", "tasks", "merge"])
    ap.add_argument("--final", action="store_true")
    a_ = ap.parse_args()
    if a_.step == "prompt":
        prompt()
    elif a_.step == "test":
        test_tasks()
    elif a_.step == "decide":
        decide()
    elif a_.step == "tasks":
        tasks(a_.final)
    else:
        merge()
