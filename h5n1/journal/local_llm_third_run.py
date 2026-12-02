"""Launcher for the third read. Runs on primary and hands work to machines that have gone idle.

    uv run --extra journal python -m h5n1.journal.local_llm_third_run status   # reads only
    uv run --extra journal python -m h5n1.journal.local_llm_third_run once     # one pass
    uv run --extra journal python -m h5n1.journal.local_llm_third_run loop     # a pass every 10 min

A machine is used only after its Gemma reads are finished (done_gemma.flag) and while neither the
reading job nor the 40-post test is running, so it never interrupts either. Each pass: copy answers
here, issue the tasks that are ready, top up every free machine to two unfinished chunks, start its
job if it is not running. Fast machines come back for more, so nothing needs balancing. Each chunk
has exactly one owner (third_assign.csv). When every machine has finished reading it runs
`local_llm_collect final` and `tasks --final`; when every chunk is answered it runs `merge`.
Restartable: everything it knows is on disk. It deletes nothing. Prints counts only.
"""
from __future__ import annotations

import argparse
import base64
import json
import subprocess
import sys
import time

import pandas as pd

from h5n1.journal.local_llm import LOC
from h5n1.journal.local_llm_collect import MACHINES, SCP
from h5n1.journal.local_llm_third import DECISION, KEY

SSH = SCP.replace("scp.exe", "ssh.exe")
W = r"C:\Users\NickS\h5n1-llm"
PY = r"C:\Users\NickS\AppData\Local\Programs\Python\Python312\python.exe"
WS = r"C:\Users\NickS\Desktop\Computer\This Computer\Workstation Setup"
WORKER = LOC.parents[2] / "h5n1" / "journal" / "local_llm_third_worker.py"
ASSIGN, FINAL = LOC / "third_assign.csv", LOC / "third_final.flag"
STAGE = LOC / "third_stage"
JOB, BACKLOG, EVERY, MAX_FAIL = "h5n1-third", 2, 600, 3
ORDER = ["cuda2R", "cuda1R", "cuda1L", "cuda2L", "arc3L"]  # fastest first
fails: dict[str, int] = {}


def say(*x) -> None:
    print(time.strftime("%H:%M:%S"), *x, flush=True)


def run(cmd: list, timeout: int = 180) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 255, "", "timed out")


def step(module: str, *args: str) -> bool:
    r = run([sys.executable, "-m", f"h5n1.journal.{module}", *args], 1800)
    say(module, *args, "ok" if r.returncode == 0 else "FAILED")
    print("\n".join((r.stdout + r.stderr).strip().splitlines()[-25:]), flush=True)
    return r.returncode == 0


def remote(m: str, ps: str) -> subprocess.CompletedProcess:
    ps = "$ErrorActionPreference='Stop';$ProgressPreference='SilentlyContinue';" + ps
    enc = base64.b64encode(ps.encode("utf-16-le")).decode()
    return run([SSH, "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", m.lower(),
                f"powershell -NoProfile -NonInteractive -EncodedCommand {enc}"])


def state(m: str) -> dict | None:
    r = remote(m, rf"""
$t=@{{}}; Get-ScheduledTask 'FleetJob-h5n1-*' | % {{ $t[$_.TaskName.Substring(9)]=[string]$_.State }}
$x='C:\Users\NickS\fleetjobs\{JOB}\exitcode.txt'
@{{ gemma=(Test-Path '{W}\done_gemma.flag'); qwen=(Test-Path '{W}\done_qwen.flag'); tasks=$t;
   server=[bool](Get-Process llama-server -ErrorAction SilentlyContinue);
   exit=$(if(Test-Path $x){{"$(Get-Content $x -TotalCount 1)".Trim()}}else{{''}}) }} | ConvertTo-Json -Compress""")
    try:
        return json.loads(r.stdout) if r.returncode == 0 else None
    except ValueError:
        return None


def pull(m: str, models: list) -> bool:
    ok = True
    for model in models:
        dst = LOC / "raw" / m / model
        dst.mkdir(parents=True, exist_ok=True)
        r = run([SCP, "-q", f"{m.lower()}:h5n1-llm/out/{model}/*.jsonl", str(dst)], 600)
        ok &= r.returncode == 0 or "No such file" in r.stderr
    return ok


def free(s: dict | None) -> bool:
    """Reads finished, and nothing of ours but the third-read job can be running."""
    if s is None or not s["gemma"]:
        return False
    busy = [k for k, v in s["tasks"].items() if v == "Running" and k != JOB]
    return not busy and (not s["server"] or s["tasks"].get(JOB) == "Running")


def read_csv(p, cols: list) -> pd.DataFrame:
    return (pd.read_csv(p, dtype=str, keep_default_na=False) if p.exists()
            else pd.DataFrame(columns=cols))


def book() -> pd.DataFrame:
    """One row per issued chunk: mode, size, owner, answers so far (copied here), failed."""
    key = read_csv(KEY, ["id", "chunk", "mode"])
    b = key.groupby(["chunk", "mode"]).size().rename("n").reset_index()
    own = read_csv(ASSIGN, ["chunk", "machine"])
    if own["chunk"].duplicated().any():
        raise SystemExit("third_assign.csv gives a chunk two owners")
    b["machine"] = b["chunk"].map(own.set_index("chunk")["machine"]).fillna("")
    done, bad = [], []
    for c, m in zip(b["chunk"], b["machine"]):
        f, seen = LOC / "raw" / m / "third" / f"{c}.jsonl", {}
        for line in (open(f, encoding="utf-8") if m and f.exists() else ()):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            seen[r["id"]] = r["answer"] is not None
        done.append(len(seen))
        bad.append(sum(not v for v in seen.values()))
    return b.assign(done=done, failed=bad)


def send(m: str, files: list) -> bool:
    """files: (local path, folder under h5n1-llm, '' for the folder itself)."""
    for p, sub in files:
        if run([SCP, "-q", str(p), f"{m.lower()}:h5n1-llm/{sub}"], 600).returncode:
            return False
    return True


def send_todo(m: str, b: pd.DataFrame) -> bool:
    """Every unfinished and finished chunk of this machine, swapped in whole: the worker re-reads
    the list while we write it."""
    STAGE.mkdir(exist_ok=True)
    mine, ps = b[b["machine"] == m], ""
    for mode in ("short", "think"):
        f = STAGE / f"{m}_todo_third_{mode}.new"
        f.write_text("\n".join(mine.loc[mine["mode"] == mode, "chunk"]) + "\n", newline="\n")
        if not send(m, [(f, "")]):
            return False
        ps += f"Move-Item -Force '{W}\\{f.name}' '{W}\\todo_third_{mode}.txt';"
    return remote(m, ps).returncode == 0


def start(m: str, modes: list) -> bool:
    cpu = m == "arc3L"
    back = "cpu" if cpu else "cuda"
    sargs = f'--server-args="-t {8 if m == "cuda1R" else 6} --swa-full"'
    lines = ["@echo off", f"cd /d {W}"]
    for mode in modes:
        extra = " --budget 4000 --ctx 9216" if mode == "think" else ""
        lines.append(f"{PY} -I -u local_llm_third_worker.py --mode {mode} --backend {back} "
                     f"--np {1 if cpu else 2}{extra} {sargs}")
        lines.append("if errorlevel 1 exit /b 1")
    STAGE.mkdir(exist_ok=True)
    f = STAGE / f"{m}_third.cmd"
    f.write_bytes(("\r\n".join(lines) + "\r\n").encode("ascii"))
    if not send(m, [(f, ""), (WORKER, ""), *[(LOC / f"prompt_third_{x}.json", "") for x in modes]]):
        return False
    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
           WS + r"\Start-FleetJob.ps1", "-Machine", m, "-Name", JOB, "-WorkDir", W, "-Exe", PY,
           "-ExemptDir", rf"{W}\{back}", "-Command", rf"cmd /c {W}\{f.name}"]
    if m != "cuda1R":
        cmd.append("-PCores")
    if m == "cuda2R":
        cmd.append("-Gpu")
    r = run(cmd, 900)
    if r.returncode:
        say(m, "start failed:", r.stderr.strip()[:200])
    return r.returncode == 0


def top_up(m: str, s: dict, b: pd.DataFrame) -> pd.DataFrame:
    running = s["tasks"].get(JOB) == "Running"
    if not running and s["exit"] not in ("", "0"):
        fails[m] = fails.get(m, 0) + 1
    elif s["exit"] == "0":
        fails[m] = 0
    if fails.get(m, 0) >= MAX_FAIL:
        say(m, "STUCK: the third-read job failed", fails[m], "times; not restarting it")
        return b
    can = b[b["machine"] == ""]
    can = can.sort_values(["mode", "chunk"], ascending=[False, True])  # think before short
    have = int(((b["machine"] == m) & (b["done"] < b["n"])).sum())
    take = list(can["chunk"][:max(0, BACKLOG - have)])
    if take:
        if not send(m, [(LOC / "chunks" / f"{c}.jsonl", "chunks/") for c in take]):
            say(m, "copy failed; chunks stay unassigned")
            return b
        own = read_csv(ASSIGN, ["chunk", "machine"])
        pd.concat([own, pd.DataFrame({"chunk": take, "machine": m})]).to_csv(ASSIGN, index=False)
        b.loc[b["chunk"].isin(take), "machine"] = m
    left = b[(b["machine"] == m) & (b["done"] < b["n"])]
    if left.empty:
        return b
    if not send_todo(m, b):  # sent every pass, so a failed copy repairs itself
        say(m, "todo copy failed; trying again next pass")
        return b
    if not running:
        modes = [x for x in ("think", "short") if (left["mode"] == x).any()]
        ok = start(m, modes)
        say(m, "job started" if ok else "NOT started", f"({', '.join(modes)})")
    if take:
        say(m, "given", ", ".join(take))
    return b


def once() -> bool:
    """One pass. True when the whole third read is merged."""
    if not DECISION.exists():
        say("no decision yet; nothing to do")
        return False
    st = {m: state(m) for m in MACHINES}
    for m in [m for m, s in st.items() if s is None]:
        say(m, "unreachable; skipped this pass")
    if not any(free(s) for s in st.values()):
        say("no machine has finished reading yet")
        return False
    got = {m: pull(m, [*MACHINES[m], "third"]) for m, s in st.items() if s}
    ready = len(got) == len(MACHINES) and all(got.values())
    reads_done = all(s and s["gemma"] and (s["qwen"] or "qwen" not in MACHINES[m])
                     for m, s in st.items())
    if not FINAL.exists():
        if ready and reads_done and step("local_llm_collect", "final") \
                and step("local_llm_third", "tasks", "--final"):
            FINAL.write_text("done")
        elif not reads_done:
            b = book()
            if int((b["machine"] == "").sum()) < BACKLOG * len(MACHINES):
                step("local_llm_third", "tasks")
    b = book()
    for m in ORDER:
        if free(st[m]):
            b = top_up(m, st[m], b)
    say(f"answered {b['done'].sum():,} of {b['n'].sum():,} issued, {b['failed'].sum()} failed, "
        f"{int((b['machine'] == '').sum())} chunks unassigned")
    if FINAL.exists() and (b["done"] >= b["n"]).all() and all(got.values()):
        return step("local_llm_third", "merge")
    return False


def status() -> None:
    for m in MACHINES:
        s = state(m)
        say(m, "unreachable" if s is None else
            f"reads done {s['gemma']}, third job {s['tasks'].get(JOB, '-')}, "
            f"usable now {free(s)}")
    b = book()
    print("decision:", DECISION.read_text() if DECISION.exists() else "none yet")
    print(b.groupby(["machine", "mode"])[["n", "done", "failed"]].sum().to_string()
          if len(b) else "nothing issued")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("step", choices=["status", "once", "loop"])
    a_ = ap.parse_args()
    if a_.step == "status":
        status()
    elif a_.step == "once":
        once()
    else:
        while True:
            try:
                if once():
                    break
            except Exception as e:  # one bad pass must not end an overnight run
                say("pass failed:", type(e).__name__)
            time.sleep(EVERY)
        say("third read merged")
