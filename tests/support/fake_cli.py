"""Run via Workspace.run_python('-m', 'tests.support.fake_cli', ...). Never launches a simulator."""

import argparse
import json
from pathlib import Path
import sys
from time import sleep

from tests.support.native_fixtures import results_csv


def main(root: Path, argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--mode", choices=("success", "error", "malformed", "no_output", "timeout"), default="success")
    parser.add_argument("--label", default="synthetic")
    args = parser.parse_args(argv)
    if args.mode == "error":
        print("Synthetic process failure", file=sys.stderr)
        return 7
    if args.mode == "timeout":
        print("Synthetic timeout started", file=sys.stderr, flush=True)
        sleep(60)
        return 124
    native = root / "native"
    try:
        channels = (native / "Demo.SFI").read_text(encoding="utf-8").splitlines()
        if channels.count("viWindVel") > 1:
            raise ValueError("Duplicate wind channel")
        if args.mode != "no_output":
            text = results_csv(wind="viWindVel" in channels)
            if args.mode == "malformed":
                text = "not a results table\n"
            with (native / "results.csv").open("x", encoding="utf-8", newline="\n") as output:
                output.write(text)
    except (OSError, ValueError) as error:
        print(f"Synthetic I/O failure: {error}", file=sys.stderr)
        return 3
    print(json.dumps({"label": args.label, "channels": channels}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(Path.cwd()))
