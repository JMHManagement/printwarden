"""Run the watcher's Claude check over saved cases and score it. Dev tool; costs API calls.

    python tools/eval_watcher.py APP_DIR CASES_DIR [--runs N] [--out results.jsonl]

APP_DIR holds the `printer_control` package to test (so an old and a new copy can be compared).
Each case is a folder with `printer.jpg` and/or `webcam1.jpg` .. `webcam3.jpg`, `status.json`
(the dashboard's /api/status reply, or just its "status" part) and `case.json`:
    {"expect": "failed" | "not_failed", "job": "path/to/job.3mf" or null, "note": "..."}
Run it on the server, where `config.toml` has the API key.
"""
import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def load_case(folder: Path, jobinfo):
    case = json.loads((folder / "case.json").read_text())
    frames = {}
    if (folder / "printer.jpg").exists():
        frames["printer"] = (folder / "printer.jpg").read_bytes()
    shots = sorted(folder.glob("webcam*.jpg"))
    for i, p in enumerate(shots):
        frames["webcam" if len(shots) == 1 else f"webcam (shot {i + 1} of {len(shots)})"] = p.read_bytes()
    status = json.loads((folder / "status.json").read_text())
    status = status.get("status", status)
    job = jobinfo.read(Path(case["job"])) if case.get("job") else None
    return case, frames, status, job


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("app_dir")
    ap.add_argument("cases_dir")
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--out")
    ap.add_argument("--key-from", default="config.toml")
    args = ap.parse_args()
    sys.path.insert(0, args.app_dir)
    from printer_control import job as jobinfo, watcher
    import tomllib
    key = tomllib.loads(Path(args.key_from).read_text())["anthropic_api_key"]
    judge = watcher.ClaudeJudge(key)
    cases = [p for p in sorted(Path(args.cases_dir).iterdir()) if (p / "case.json").exists()]

    def one(item):
        folder, run = item
        case, frames, status, job = load_case(folder, jobinfo)
        t = time.time()
        try:
            v = judge.look(frames, status, case.get("detector"), job)
        except Exception as e:  # report, keep going
            return {"case": folder.name, "run": run, "error": str(e)}
        row = {"case": folder.name, "run": run, "expect": case["expect"], "seconds": round(time.time() - t, 1)}
        if v is None:
            row["verdict"] = None
        else:
            row.update(verdict=v.verdict, confidence=v.confidence, reason=v.reason,
                       **{k: getattr(v, k) for k in ("failure_mode",) if hasattr(v, k)})
        # A pause needs a failed verdict at >= MIN_CONFIDENCE (twice in a row in the real watcher).
        row["would_strike"] = bool(v and v.verdict == "failed" and v.confidence >= watcher.MIN_CONFIDENCE)
        row["right"] = row["would_strike"] == (case["expect"] == "failed")
        return row

    items = [(c, r) for c in cases for r in range(args.runs)]
    with ThreadPoolExecutor(6) as pool:
        rows = list(pool.map(one, items))
    out = open(args.out, "w") if args.out else None
    for row in rows:
        line = json.dumps(row)
        print(line)
        if out:
            out.write(line + "\n")
    scored = [r for r in rows if "right" in r]
    fails = [r for r in scored if r["expect"] == "failed"]
    fine = [r for r in scored if r["expect"] != "failed"]
    print(f"\ncaught {sum(r['would_strike'] for r in fails)}/{len(fails)} failures; "
          f"false strikes {sum(r['would_strike'] for r in fine)}/{len(fine)} normal; "
          f"errors {len(rows) - len(scored)}", file=sys.stderr)


if __name__ == "__main__":
    main()
