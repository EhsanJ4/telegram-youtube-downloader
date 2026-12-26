"""CLI diagnostic runner for terminal troubleshooting."""
from __future__ import annotations

import json
import sys

import cookies
import downloader
import yt_runtime


def main() -> int:
    url = sys.argv[1] if len(sys.argv) > 1 else cookies.TEST_VIDEO
    print(f"Running diagnostics for: {url}\n")

    print("== JS Runtime ==")
    print(json.dumps(yt_runtime.status(), indent=2))
    print()

    print("== Package Stack ==")
    print(json.dumps(yt_runtime.package_status(), indent=2))
    print()

    print("== Cookies ==")
    print(cookies.startup_report())
    print()

    print("== PO Token Provider ==")
    print(json.dumps(cookies.pot_provider_status(), indent=2))
    print()

    print("== Downloader Probe ==")
    report = downloader.diagnose(url)
    print(json.dumps(report, indent=2))
    print()

    ok = any(r["ok"] for r in report["results"])
    print(f"Overall status: {'OK' if ok else 'FAILED'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
