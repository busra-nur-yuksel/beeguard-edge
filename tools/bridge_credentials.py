"""Copy ONE simulated device's credentials into the bridge's credentials file.

    python tools/bridge_credentials.py --devices E:\\beeguard\\simulator\\devices.json --name SIM-DEMO-1

The source is the platform's ``simulator/devices.json`` (created by
``backend/scripts/seed_dev.py``; gitignored). The key is never printed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import load_config, resolve_path  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--devices", required=True, type=Path)
    p.add_argument("--name", default="SIM-DEMO-1")
    p.add_argument("--config", action="append", default=["configs/sim_bridge.toml"])
    args = p.parse_args(argv)
    devices = json.loads(args.devices.read_text(encoding="utf-8"))["devices"]
    match = [d for d in devices if args.name in (d.get("name"), d.get("deviceId"))]
    if not match:
        print(f"device {args.name!r} not found in {args.devices}", file=sys.stderr)
        return 1
    cfg = load_config(*args.config)
    target = resolve_path(cfg.bridge.credentials_file)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"deviceId": match[0]["deviceId"], "deviceKey": match[0]["deviceKey"]}),
                      encoding="utf-8")
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    print(f"credentials of {args.name} written to {target} (key not shown)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
