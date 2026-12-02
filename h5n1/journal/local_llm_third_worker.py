"""Third read: Gemma, shown the post and both earlier answers in shuffled order.

    python local_llm_third_worker.py --mode short|think --backend cuda --np 2 [--server-args "..."]

mode short: thinking off; the answer starts with a short `rationale` (prompt_third_short.json).
mode think: thinking on, at most --budget tokens (prompt_third_think.json).

Same folder and rules as local_llm_worker.py (kept separate because a running chain re-opens that
file). Reads todo_third_<mode>.txt and chunks/, writes out/<--out>/. Neither the thinking nor the
rationale is stored or printed, only its length.
"""
import argparse
import concurrent.futures as cf
import json
import socket
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import local_llm_worker as w  # noqa: E402


def ask(prompt: dict, t: dict, mode: str, max_tokens: int) -> dict:
    user = {k: t[k] for k in ("date", "lang", "text", "truncated", "read_1", "read_2")}
    body = {"messages": [{"role": "system", "content": prompt["system"]},
                         {"role": "user", "content": json.dumps(user, ensure_ascii=False)}],
            "temperature": 0, "seed": 1, "max_tokens": max_tokens, "cache_prompt": True,
            "chat_template_kwargs": {"enable_thinking": mode == "think"},
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "label", "strict": True,
                                                "schema": prompt["schema"]}}}
    t0 = time.time()
    r = w.call("/v1/chat/completions", body, timeout=1800)
    c, tm = r["choices"][0], r.get("timings", {})
    rec = {"id": t["id"], "finish": c.get("finish_reason"), "sec": round(time.time() - t0, 1),
           "think_chars": len(c["message"].get("reasoning_content") or ""),
           "predicted_n": tm.get("predicted_n"), "predicted_tps": tm.get("predicted_per_second"),
           "cache_n": tm.get("cache_n"), "prompt_n": tm.get("prompt_n")}
    ans = json.loads(c["message"]["content"])
    if set(ans) != set(prompt["schema"]["required"]):
        raise ValueError("wrong keys")
    rec["rationale_chars"] = len(ans.pop("rationale", ""))
    return {**rec, "mode": mode, "answer": ans}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["short", "think"], required=True)
    ap.add_argument("--out", default="third", help="folder under out/")
    ap.add_argument("--backend", required=True)
    ap.add_argument("--np", type=int, default=2)
    ap.add_argument("--ctx", type=int, default=8192)
    ap.add_argument("--budget", type=int, default=4000, help="most thinking tokens per post")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--server-args", default="")
    a = ap.parse_args()
    a.model = "gemma"
    if a.mode == "think":
        a.server_args += f" --reasoning-format deepseek --reasoning-budget {a.budget}"
    else:
        a.budget = 0
    prompt = json.loads((HERE / f"prompt_third_{a.mode}.json").read_text(encoding="utf-8"))
    out = HERE / "out" / a.out
    out.mkdir(parents=True, exist_ok=True)
    meta = {"machine": socket.gethostname(), "model": "gemma", "file": w.FILES["gemma"],
            "build": w.BUILD, "backend": a.backend, "prompt_version": prompt["version"],
            "budget": a.budget}
    srv = w.start_server(a)
    print(f"server ready {json.dumps(meta)}", flush=True)
    lock, n, bad, t0 = threading.Lock(), 0, 0, time.time()

    def one(t, fh):
        nonlocal n, bad
        rec, err = None, ""
        for _ in range(w.MAX_TRIES):
            try:
                rec = ask(prompt, t, a.mode, a.budget + 500)
                break
            except (ValueError, KeyError, OSError) as e:
                err = type(e).__name__  # the type only; a message could quote the post
        if rec is None and srv.poll() is not None:
            return  # the server died: leave the post undone, do not record a failed answer
        with lock:
            n += 1
            bad += rec is None
            fh.write(json.dumps({**(rec or {"id": t["id"], "answer": None, "error": err}), **meta},
                                ensure_ascii=False) + "\n")
            fh.flush()
            if n % 10 == 0:
                print(f"{time.strftime('%F %T')} {n} posts, {bad} failed, "
                      f"{3600 * n / (time.time() - t0):.0f}/h", flush=True)

    try:
        while not (a.limit and n >= a.limit):
            todo = None
            for name in (HERE / f"todo_third_{a.mode}.txt").read_text().split():
                tasks = [json.loads(x) for x in
                         open(HERE / "chunks" / f"{name}.jsonl", encoding="utf-8")]
                f = out / f"{name}.jsonl"
                good = []
                for x in (open(f, encoding="utf-8") if f.exists() else ()):
                    try:
                        good.append(json.loads(x))
                    except ValueError:
                        pass  # a line cut off by a stop
                if f.exists():
                    f.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in good),
                                 encoding="utf-8")
                done = {r["id"] for r in good}
                left = [t for t in tasks if t["id"] not in done]
                if left:
                    todo = (f, left[:a.limit - n] if a.limit else left)
                    break
            if todo is None:
                print("all third-read chunks done", flush=True)
                break
            f, left = todo
            with open(f, "a", encoding="utf-8") as fh, cf.ThreadPoolExecutor(a.np) as ex:
                list(ex.map(lambda t: one(t, fh), left))
            if srv.poll() is not None:
                raise SystemExit(f"llama-server died with {srv.returncode}")
    finally:
        srv.terminate()
    print(f"finished {n} posts, {bad} failed, {3600 * n / max(1, time.time() - t0):.0f}/h",
          flush=True)


if __name__ == "__main__":
    main()
