"""Database tables for the open-weight (local LLM) labels, beside the Claude ones, never over them.

    uv run python -m h5n1.journal.local_llm_tables local   # three tables in the local h5n1_journal
    uv run python -m h5n1.journal.local_llm_tables gcp     # copy them to Cloud SQL h5n1_journal

    journal.post_label_local    one final label row per reader-set post (local_llm_third merge)
    journal.post_read_local     Gemma, Qwen and the third read side by side, with how the label
                                was reached, which read the third reader saw first and its mode
    journal.post_funnel_local   label_funnel.py build run on post_label_local (steps 9-16); what
                                tracks.py, mechanism.py and sensitivity.py read with H5N1_LABELS=local

Both steps refuse if any of the three tables already exists in the target database: nothing is
replaced or dropped. Labels and place names only; no post text and no third-read rationale.
`gcp` needs the Cloud SQL proxy on 5433 and copies with pg_dump / pg_restore (no owner, no grants).
"""
from __future__ import annotations

import argparse
import os
import subprocess
import tempfile
from pathlib import Path

import pandas as pd
from dotenv import dotenv_values
from sqlalchemy import text

from h5n1.journal import label_funnel as LF
from h5n1.journal.labels import STATES, derive
from h5n1.journal.local_llm import LOC
from h5n1.journal.localdb import LOCAL_DB, LOCAL_PORT, PG_BIN, REPO, SOURCE_PORT, assert_local, local_engine

RUN_ID = "local_llm_2026-12-02"
FIELDS = ["relevant", "topic", "content_class", "local_place", "illness", "exclude", "place_state",
          "place_name"]
TABLES = ["post_label_local", "post_read_local", "post_funnel_local"]
GCP_DB = "h5n1_journal"


def existing(cn) -> list[str]:
    r = cn.execute(text("SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema = 'journal' AND table_name = ANY(:t)"), {"t": TABLES})
    return sorted(x[0] for x in r)


def frames() -> tuple[pd.DataFrame, pd.DataFrame]:
    m = pd.read_parquet(LOC / "merged_local.parquet")
    key = pd.read_csv(LOC / "third_key.csv", dtype=str, keep_default_na=False).set_index("id")
    if m["id"].duplicated().any() or len(m) != 45712:
        raise SystemExit("merged_local.parquet is not one row per reader-set post")
    # the stored flags must follow from the stored labels
    us = m["place_state"].isin(STATES)
    if not ((m["sentiment_set"] == ((m["relevant"] == "yes") & us)).all()
            and (m["sighting"] == (derive(m)["sighting_candidate"] & us)).all()):
        raise SystemExit("sentiment_set / sighting do not follow from the merged labels")
    lab = m[["platform", "post_id"] + FIELDS + ["label_source"]].assign(run_id=RUN_ID)
    read = m[["platform", "post_id", "label_source", "read_1"]].copy()
    read["third_mode"] = m["id"].map(key["mode"]).where(m["label_source"] == "third_read")
    for who in ("gemma", "qwen", "third"):
        for f in FIELDS:
            read[f"{who}_{f}"] = m[f"{who}_{f}"]
    return lab, read.assign(run_id=RUN_ID)


def local() -> None:
    eng = local_engine()
    assert_local(eng)
    with eng.connect() as cn:
        if found := existing(cn):
            raise SystemExit(f"already in the local database, not replaced: {found}")
    lab, read = frames()
    with eng.begin() as cn:
        for name, d, note in (
                ("post_label_local", lab, "one final open-weight label row per reader-set post: "
                 "Gemma 4 26B and Qwen3.5-9B reads, a Gemma third read where they differed on "
                 "sighting, sentiment-set membership or state (label_source). Built by "
                 "local_llm_tables.py from local_llm_third merge."),
                ("post_read_local", read, "Gemma, Qwen and third-read answers side by side per "
                 "post_label_local post; read_1 is the read the third reader saw first, "
                 "third_mode think or short. Built by local_llm_tables.py.")):
            d.to_sql(name, cn, schema="journal", index=False, chunksize=2000, method="multi")
            cn.execute(text(f"ALTER TABLE journal.{name} ADD PRIMARY KEY (platform, post_id)"))
            assert "'" not in note
            cn.execute(text(f"COMMENT ON TABLE journal.{name} IS 'Journal rebuild: {note}'"))
    f = LF.build(lab.drop(columns="run_id"), "post_funnel_local", LF.OUT / "label_funnel_local.parquet",
                 "the state from the open-weight labels (post_label_local)")
    merged = pd.read_parquet(LOC / "merged_local.parquet").set_index(["platform", "post_id"])
    f = f.set_index(["platform", "post_id"])
    if not ((f["sentiment_set"] == merged.loc[f.index, "sentiment_set"]).all()
            and (f["step"].isin([0, 15, 16]) == merged.loc[f.index, "sighting"]).all()):
        raise SystemExit("post_funnel_local disagrees with merged_local: check before using it")
    print("post_label_local", len(lab), "| post_read_local", len(read), "| post_funnel_local", len(f))


def gcp() -> None:
    env = dotenv_values(REPO / ".env")
    if int(env["DB_PORT"]) != SOURCE_PORT:
        raise SystemExit("expected the Cloud SQL proxy port in .env")
    pg = {**os.environ, "PGPASSWORD": env["DB_PASSWORD"]}
    cloud = ["-h", env.get("DB_HOST", "127.0.0.1"), "-p", str(SOURCE_PORT), "-U", env["DB_USER"], "-d", GCP_DB]
    q = ("SELECT string_agg(table_name, ',') FROM information_schema.tables WHERE table_schema='journal' "
         f"AND table_name IN ({','.join(repr(t) for t in TABLES)})")
    r = subprocess.run([str(PG_BIN / "psql"), *cloud, "-tAc", q], env=pg, capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"cannot reach Cloud SQL {GCP_DB}: {r.stderr.strip()}")
    if r.stdout.strip():
        raise SystemExit(f"already in Cloud SQL {GCP_DB}, not replaced: {r.stdout.strip()}")
    with tempfile.TemporaryDirectory() as t:
        dump = Path(t) / "local_labels.dump"
        subprocess.run([str(PG_BIN / "pg_dump"), "-h", "localhost", "-p", str(LOCAL_PORT), "-U", "postgres",
                        "-d", LOCAL_DB, "-Fc", "-f", str(dump)] + [x for n in TABLES for x in ("-t", f"journal.{n}")],
                       check=True)
        subprocess.run([str(PG_BIN / "pg_restore"), *cloud, "--no-owner", "--no-privileges",
                        "--single-transaction", "--exit-on-error", str(dump)], env=pg, check=True)
    eng = local_engine()
    with eng.connect() as cn:
        want = {n: cn.execute(text(f"SELECT count(*) FROM journal.{n}")).scalar() for n in TABLES}
    for n, k in want.items():
        r = subprocess.run([str(PG_BIN / "psql"), *cloud, "-tAc", f"SELECT count(*) FROM journal.{n}"],
                           env=pg, capture_output=True, text=True, check=True)
        got = int(r.stdout.strip())
        print(f"journal.{n}: local {k:,}, Cloud SQL {got:,}", "ok" if got == k else "DIFFERENT")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("step", choices=["local", "gcp"])
    {"local": local, "gcp": gcp}[ap.parse_args().step]()
