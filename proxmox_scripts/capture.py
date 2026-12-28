"""Capture live Proxmox VM definitions into vms.json (read-only)."""

from __future__ import annotations

import argparse
import datetime
import json
import sys

from pve_client import PVE
from vmspec import build_spec

DEFAULT_NAMES = ["winvm", "winvm02", "winsrv"]


def capture(client, node: str, names: list[str] | None = None,
            vmids: list[int] | None = None, drop_usb: bool = True) -> dict:
    """Read the given VMs (by name or vmid) and return a definitions document."""
    names = names or DEFAULT_NAMES
    inventory = client.get(f"/nodes/{node}/qemu")
    selected = []
    for vm in inventory:
        if vmids:
            if int(vm["vmid"]) in vmids:
                selected.append(vm)
        elif vm.get("name") in names:
            selected.append(vm)
    if not selected:
        raise SystemExit(f"no VMs matched names={names} vmids={vmids} on node {node}")
    specs = []
    for vm in sorted(selected, key=lambda v: int(v["vmid"])):
        config = client.get(f"/nodes/{node}/qemu/{vm['vmid']}/config")
        specs.append(build_spec(vm["vmid"], vm.get("name", ""), config, drop_usb=drop_usb))
    version = client.get("/version")
    return {
        "captured_at": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source_host": client.host,
        "pve_version": version.get("version"),
        "node": node,
        "vms": specs,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Capture Proxmox VM definitions (read-only).")
    ap.add_argument("--out", default="vms.json", help="output file (default: vms.json)")
    ap.add_argument("--node", default=None, help="node name (default: first online node)")
    ap.add_argument("--vmids", default=None, help="comma-separated VMIDs (default: by name)")
    ap.add_argument("--names", default=",".join(DEFAULT_NAMES), help="comma-separated VM names")
    ap.add_argument("--keep-usb", action="store_true", help="keep usb passthrough entries")
    args = ap.parse_args(argv)

    client = PVE()
    node = args.node or client.node()
    vmids = [int(v) for v in args.vmids.split(",")] if args.vmids else None
    doc = capture(client, node, names=args.names.split(","), vmids=vmids,
                  drop_usb=not args.keep_usb)
    with open(args.out, "w") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")
    print(f"captured {len(doc['vms'])} VM(s) from {doc['source_host']} node {node} "
          f"(PVE {doc['pve_version']}) -> {args.out}")
    for spec in doc["vms"]:
        req = spec["requirements"]
        print(f"  {spec['vmid']:>4}  {spec['name']:<10} storages={','.join(req['storages'])} "
              f"isos={','.join(req['isos']) or '-'} bridges={','.join(req['bridges']) or '-'}")
        for key in spec["dropped"]:
            if key.startswith("usb"):
                print(f"        dropped {key}={spec['dropped'][key]} (physical USB passthrough)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
