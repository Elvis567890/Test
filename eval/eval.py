from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict, List


def check_manifest(data: Dict[str, Any], min_clips: int) -> List[str]:
    errs: List[str] = []
    clips = data.get("clips")
    if not isinstance(clips, list) or len(clips) < min_clips:
        errs.append(f"Need >= {min_clips} clips, got {len(clips) if isinstance(clips, list) else 0}")
        return errs
    for i, item in enumerate(clips):
        for req in ("id", "path", "expected_bpm", "expected_key", "expected_style", "license"):
            if req not in item:
                errs.append(f"Clip {i} missing {req}")
    return errs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--mode", choices=["smoke", "gate"], default="smoke")
    ap.add_argument("--min-clips", type=int, default=0)
    args = ap.parse_args()

    with open(args.manifest, "r", encoding="utf-8") as f:
        data = json.load(f)

    needed = args.min_clips if args.min_clips > 0 else (15 if args.mode == "gate" else 1)
    errs = check_manifest(data, needed)
    if errs:
        for e in errs:
            print(f"FAIL: {e}")
        return 1
    print(f"PASS: manifest={args.manifest} mode={args.mode} count={len(data['clips'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
