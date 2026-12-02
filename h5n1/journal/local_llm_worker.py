"""Worker for the local-LLM rescoring. Runs on a fleet machine; Python standard library only.

    python local_llm_worker.py --model gemma|qwen --backend cuda|cpu|vulkan --np 2 [--limit N]

Folder layout next to this script (C:\\Users\\NickS\\h5n1-llm):
    prompt.json                 system prompt, JSON schema, prompt version (written by local_llm.py)
    todo_<model>.txt            chunk names, one per line; re-read before every chunk, so the list
                                can be changed while the worker runs
    chunks/<name>.jsonl         the posts
    out/<model>/<name>.jsonl    one answer per post, appended as it is produced (resumable)

It starts its own llama-server on 127.0.0.1 and stops it at the end. Nothing leaves the machine.
Post text is never printed or logged; logs hold counts and timings only.
"""
import argparse
import concurrent.futures as cf
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
FILES = {"gemma": "gemma-4-26B-A4B-it-UD-Q4_K_M.gguf", "qwen": "Qwen3.5-9B-Q4_K_M.gguf"}
BUILD = "b12774"
PORT = 8137
MAX_TRIES = 2


def call(path: str, body=None, timeout=900):
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}",
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def start_server(a) -> subprocess.Popen:
    exe = next((HERE / a.backend).rglob("llama-server.exe"))
    cmd = [str(exe), "-m", str(HERE / FILES[a.model]), "--host", "127.0.0.1", "--port", str(PORT),
           "-np", str(a.np), "-c", str(a.ctx * a.np), "--jinja", "--no-webui"] + a.server_args.split()
    log = open(HERE / f"server_{a.model}.log", "w")  # server log: default verbosity, no prompts
    p = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, cwd=exe.parent)
    for _ in range(600):
        if p.poll() is not None:
            raise SystemExit(f"llama-server exited with {p.returncode}; see {log.name}")
        try:
            if call("/health", timeout=5).get("status") == "ok":
                return p
        except (urllib.error.URLError, OSError, ValueError):
            pass
        time.sleep(1)
    p.kill()
    raise SystemExit("llama-server did not become ready")


def ask(prompt, post, think) -> dict:
    body = {"messages": [{"role": "system", "content": prompt["system"]},
                         {"role": "user", "content": json.dumps(
                             {k: post[k] for k in ("date", "lang", "text", "truncated")},
                             ensure_ascii=False)}],
            "temperature": 0, "seed": 1, "max_tokens": 4096 if think else 300, "cache_prompt": True,
            "chat_template_kwargs": {"enable_thinking": think},
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "label", "strict": True,
                                                "schema": prompt["schema"]}}}
    t0 = time.time()
    r = call("/v1/chat/completions", body)
    tm = r.get("timings", {})
    ans = json.loads(r["choices"][0]["message"]["content"])
    if set(ans) != set(prompt["schema"]["required"]):
        raise ValueError("wrong keys")
    return {"id": post["id"], "answer": ans, "sec": round(time.time() - t0, 2),
            "cache_n": tm.get("cache_n"), "prompt_n": tm.get("prompt_n"),
            "predicted_n": tm.get("predicted_n"), "prompt_tps": tm.get("prompt_per_second"),
            "predicted_tps": tm.get("predicted_per_second")}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", choices=FILES, required=True)
    ap.add_argument("--backend", required=True)
    ap.add_argument("--np", type=int, default=2)
    ap.add_argument("--ctx", type=int, default=8192)
    ap.add_argument("--limit", type=int, default=0, help="stop after this many posts (trial)")
    ap.add_argument("--server-args", default="")
    a = ap.parse_args()
    prompt = json.loads((HERE / "prompt.json").read_text(encoding="utf-8"))
    out = HERE / "out" / a.model
    out.mkdir(parents=True, exist_ok=True)
    meta = {"machine": socket.gethostname(), "model": a.model, "file": FILES[a.model],
            "build": BUILD, "backend": a.backend, "prompt_version": prompt["version"]}
    lock, n, bad, t0 = threading.Lock(), 0, 0, time.time()
    srv = start_server(a)
    print(f"server ready after {time.time() - t0:.0f}s {json.dumps(meta)}", flush=True)
    t0 = time.time()

    def one(post, fh):
        nonlocal n, bad
        rec = None
        for _ in range(MAX_TRIES):
            try:
                rec = ask(prompt, post, False)
                break
            except (ValueError, KeyError, urllib.error.URLError, OSError) as e:
                err = type(e).__name__  # the type only; a message could quote the post
        if rec is None:
            rec = {"id": post["id"], "answer": None, "error": err}
        with lock:
            fh.write(json.dumps({**rec, **meta}, ensure_ascii=False) + "\n")
            fh.flush()
            n += 1
            bad += rec["answer"] is None
            if n % 100 == 0:
                print(f"{time.strftime('%F %T')} {n} posts, {bad} failed, "
                      f"{3600 * n / (time.time() - t0):.0f}/h", flush=True)

    try:
        while True:
            names = [x.strip() for x in (HERE / f"todo_{a.model}.txt").read_text().splitlines()
                     if x.strip()]
            todo = None
            for name in names:
                posts = [json.loads(x) for x in
                         open(HERE / "chunks" / f"{name}.jsonl", encoding="utf-8")]
                f = out / f"{name}.jsonl"
                done = set()
                if f.exists():
                    good = []
                    for x in open(f, encoding="utf-8"):
                        try:
                            good.append(json.loads(x))
                        except ValueError:
                            pass  # a line cut off by a stop
                    done = {r["id"] for r in good}
                    tmp = f.with_suffix(".tmp")
                    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in good),
                                   encoding="utf-8")
                    os.replace(tmp, f)
                left = [p for p in posts if p["id"] not in done]
                if left:
                    todo = (f, left)
                    break
            if todo is None:
                print("all chunks done", flush=True)
                break
            f, left = todo
            if a.limit:
                left = left[:max(0, a.limit - n)]
            with open(f, "a", encoding="utf-8") as fh, cf.ThreadPoolExecutor(a.np) as ex:
                list(ex.map(lambda p: one(p, fh), left))
            if srv.poll() is not None:
                raise SystemExit(f"llama-server died with {srv.returncode}")
            if a.limit and n >= a.limit:
                break
    finally:
        srv.terminate()
    print(f"finished {n} posts, {bad} failed, {time.time() - t0:.0f}s, "
          f"{3600 * n / max(1, time.time() - t0):.0f}/h", flush=True)


if __name__ == "__main__":
    sys.exit(main())
