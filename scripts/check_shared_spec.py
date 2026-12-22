"""Check (or with --update, refresh) the contracts copied from bayt-al-hikma at the pinned tag.

The tag is BAYT_AL_HIKMA_VERSION in services/api/src/ibn_sina/spec/__init__.py.
"""

from __future__ import annotations

import re
import sys
import urllib.request
from pathlib import Path

SPEC = Path(__file__).resolve().parents[1] / "services" / "api" / "src" / "ibn_sina" / "spec"
URL = "https://raw.githubusercontent.com/forhad-h/bayt-al-hikma/{version}/spec/{name}"


def main() -> int:
    update = "--update" in sys.argv[1:]
    version = re.search(r'BAYT_AL_HIKMA_VERSION = "([^"]+)"', (SPEC / "__init__.py").read_text()).group(1)
    stale = []
    for path in sorted(SPEC.glob("*.json")):
        with urllib.request.urlopen(URL.format(version=version, name=path.name), timeout=30) as resp:
            upstream = resp.read()
        if upstream != path.read_bytes():
            if update:
                path.write_bytes(upstream)
                print(f"updated {path.name} from bayt-al-hikma {version}")
            else:
                stale.append(path.name)
        else:
            print(f"{path.name} matches bayt-al-hikma {version}")
    for name in stale:
        print(f"{name} differs from bayt-al-hikma {version}: run `make sync-shared-spec`", file=sys.stderr)
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
