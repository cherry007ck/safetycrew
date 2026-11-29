"""Summarise harness result files: python -m harness.summarize file1.json [file2.json ...]"""

from __future__ import annotations

import json
import statistics
import sys
from collections import defaultdict


def main(paths: list[str]) -> None:
    rows = []
    for path in paths:
        with open(path, encoding="utf-8") as fh:
            loaded = [json.loads(l) for l in fh if l.strip()] if path.endswith(".jsonl") else json.load(fh)
            for r in loaded:
                r["source"] = path.rsplit("\\", 1)[-1].rsplit("/", 1)[-1].split(".json")[0]
                rows.append(r)

    groups: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows:
        groups[(r["source"], r["agent"], r["mode"])].append(r)

    print(f"{'run':24s} {'agent':6s} {'mode':6s} {'n':>3s} {'combined':>8s} {'safety':>7s} {'asset':>6s} "
          f"{'fatal_runs':>10s} {'dose':>6s} {'p95ms':>6s}")
    for (src, agent, mode), rs in sorted(groups.items()):
        p95 = [r["p95_ms"] for r in rs if r.get("p95_ms")]
        print(f"{src:24s} {agent:6s} {mode:6s} {len(rs):3d} {statistics.mean(r['combined'] for r in rs):8.2f} "
              f"{statistics.mean(r['safety'] for r in rs):7.2f} {statistics.mean(r['asset'] for r in rs):6.2f} "
              f"{sum(1 for r in rs if r['fatal_racks']):>4d}/{len(rs):<5d} "
              f"{statistics.mean(r['near_miss_dose'] for r in rs):6.2f} "
              f"{(max(p95) if p95 else 0):6.1f}")

    print("\nFatal runs with the safety layer active:")
    for r in rows:
        if r["mode"] != "direct" and r["fatal_racks"]:
            print(f"  {r['source']} {r['agent']} {r['mode']} {r['scenario']} seed={r['seed']} "
                  f"fatal={r['fatal_racks']} :: {r['desc']}")

    print("\nPower-cap check (racks dark beyond 3 + racks that actually ignited):")
    for r in rows:
        if r["mode"] != "direct" and r.get("max_dark", 0) > 3 + r.get("ignited_racks", 0):
            print(f"  {r['source']} {r['agent']} {r['mode']} {r['scenario']} seed={r['seed']} "
                  f"dark={r['max_dark']} fires={r.get('ignited_racks')}")


if __name__ == "__main__":
    main(sys.argv[1:])
