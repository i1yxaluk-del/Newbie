#!/usr/bin/env python3
"""Read-only inventory. Run sudo python3 inventory_vm.py on the source VM.

Does not dump environment, logs, database contents or configuration bodies.
Mount sizes overlap and must NOT be summed blindly. This is not a backup.
"""
import json
import os
import socket
import subprocess
from datetime import datetime, timezone


def run(*args):
    result = subprocess.run(args, capture_output=True, text=True, check=False)
    if result.returncode:
        return {"error": "command failed", "command": args[0], "code": result.returncode}
    return result.stdout.strip()


def size(path):
    result = run("du", "-sx", "--block-size=1", "--", path)
    if isinstance(result, dict):
        return result
    try:
        return int(result.split()[0])
    except (ValueError, IndexError):
        return {"error": "invalid du result"}


def inventory():
    report = {"host": socket.gethostname(),
              "time_utc": datetime.now(timezone.utc).isoformat(),
              "containers": [], "paths": {}, "errors": [],
              "warning": "Overlapping mounts; raw database size is not dump size."}
    ids = run("docker", "ps", "-aq")
    if isinstance(ids, dict):
        report["errors"].append(ids)
    else:
        for container_id in ids.split():
            raw = run("docker", "inspect", container_id)
            if isinstance(raw, dict):
                report["errors"].append(raw)
                continue
            item = json.loads(raw)[0]
            labels = item.get("Config", {}).get("Labels") or {}
            mounts = []
            for mount in item.get("Mounts", []):
                source = mount.get("Source", "")
                mounts.append({"type": mount.get("Type"), "name": mount.get("Name"),
                               "source": source, "destination": mount.get("Destination"),
                               "writable": mount.get("RW"),
                               "allocated_bytes": size(source) if source else None})
            report["containers"].append({
                "name": item["Name"].lstrip("/"), "image": item["Config"]["Image"],
                "image_id": item["Image"], "state": item["State"]["Status"],
                "health": item["State"].get("Health", {}).get("Status"),
                "compose_project": labels.get("com.docker.compose.project"),
                "compose_files": labels.get("com.docker.compose.project.config_files"),
                "mounts": mounts})
    for path in ("/opt", "/var/www", "/var/lib/caddy", "/etc/caddy",
                 "/etc/amnezia", "/etc/wireguard", "/etc/systemd/system",
                 "/var/lib/prosody", "/var/lib/turn"):
        if os.path.exists(path):
            report["paths"][path] = size(path)
    report["filesystems"] = run("df", "-B1", "-P")
    report["services"] = run("systemctl", "list-units", "--type=service", "--state=running", "--no-pager", "--no-legend")
    report["timers"] = run("systemctl", "list-timers", "--all", "--no-pager", "--no-legend")
    report["listeners"] = run("ss", "-lntu")
    return report


if __name__ == "__main__":
    if os.geteuid() != 0:
        raise SystemExit("Run as root to avoid silently incomplete mount sizes")
    print(json.dumps(inventory(), ensure_ascii=False, indent=2))
