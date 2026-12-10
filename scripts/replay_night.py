"""Replay a night file against a running service and diff every graded field.

Usage: python -m scripts.replay_night http://localhost:8000 [problem_set/Night_Watch_Night_0.json]
Out-of-order waves are sent concurrently in the order the file lists them. A fresh session id is
used per run so the same file can be replayed against a long-running server.
"""

import asyncio
import json
import sys
import time
import uuid

import httpx

GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts", "error")


async def main(base, path):
    night = json.load(open(path, encoding="utf-8"))
    sid = f"replay-{uuid.uuid4().hex[:8]}"
    deliveries = night["deliveries"]
    by_seq = {d["event"]["seq"]: d for d in deliveries}
    waves = {s: w["order"] for w in night.get("waves", []) for s in w["order"]}
    failures, sent = 0, set()
    async with httpx.AsyncClient(base_url=base, timeout=10) as client:

        async def send(d):
            t0 = time.monotonic()
            r = await client.post("/decide", json={**d["event"], "session_id": sid})
            return d, r, time.monotonic() - t0

        for d in deliveries:
            seq = d["event"]["seq"]
            if seq in sent:
                continue
            group = [by_seq[s] for s in waves.get(seq, [seq])]
            sent.update(g["event"]["seq"] for g in group)
            tasks = []
            for g in group:
                tasks.append(asyncio.ensure_future(send(g)))
                await asyncio.sleep(0.02)
            for d2, r, dt in await asyncio.gather(*tasks):
                got = r.json()
                diffs = [k for k in GRADED if d2["body"].get(k) != got.get(k)]
                if r.status_code != d2["status"]:
                    diffs.insert(0, f"status {r.status_code}!={d2['status']}")
                failures += bool(diffs)
                print(
                    f"seq {d2['event']['seq']:>3} {d2['event']['type']:<15} {dt * 1000:6.0f} ms",
                    "OK" if not diffs else f"DIFF {diffs}\n    want {d2['body']}\n    got  {got}",
                )
    print(f"{len(deliveries) - failures}/{len(deliveries)} deliveries match")
    return failures


if __name__ == "__main__":
    base = sys.argv[1]
    path = sys.argv[2] if len(sys.argv) > 2 else "problem_set/Night_Watch_Night_0.json"
    sys.exit(1 if asyncio.run(main(base, path)) else 0)
