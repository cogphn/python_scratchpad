"""Re-create Proxmox VMs from a captured definitions file.

    python recreate.py plan    --defs vms.json     # show what would be created
    python recreate.py apply   --defs vms.json     # create the VMs
    python recreate.py verify  --defs vms.json     # compare live VMs to the file
    python recreate.py destroy --defs vms.json --yes
"""

from __future__ import annotations

import argparse
import json
import sys

from pve_client import PVE
from vmspec import NON_REPRODUCIBLE, create_params, diff_config


class PreflightError(RuntimeError):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def load_defs(path: str) -> dict:
    with open(path) as fh:
        return json.load(fh)


def _vmid_of(spec: dict, vmid_map: dict[int, int] | None) -> int:
    vmid_map = vmid_map or {}
    return int(vmid_map.get(spec["vmid"], spec["vmid"]))


def preflight(client, node: str, specs: list[dict],
              vmid_map: dict[int, int] | None = None,
              force: bool = False) -> tuple[list[str], list[str]]:
    """Return (errors, warnings). Errors block the apply."""
    errors: list[str] = []
    warnings: list[str] = []

    storages = {s["storage"]: s for s in client.get(f"/nodes/{node}/storage")}
    for spec in specs:
        req = spec["requirements"]
        for name in req["disk_storages"]:
            entry = storages.get(name)
            if entry is None:
                errors.append(f"storage '{name}' does not exist on node {node}")
            elif not entry.get("active"):
                errors.append(f"storage '{name}' is not active on node {node}")
            elif "images" not in str(entry.get("content", "")):
                errors.append(f"storage '{name}' cannot hold images (content={entry.get('content')})")
        for name in req["iso_storages"]:
            entry = storages.get(name)
            if entry is None:
                errors.append(f"storage '{name}' does not exist on node {node}")
            elif not entry.get("active"):
                errors.append(f"storage '{name}' is not active on node {node}")
            elif "iso" not in str(entry.get("content", "")):
                errors.append(f"storage '{name}' cannot hold ISOs (content={entry.get('content')})")

    for spec in specs:
        for volid in spec["requirements"]["isos"]:
            storage, _, vol = volid.partition(":")
            try:
                content = client.get(f"/nodes/{node}/storage/{storage}/content", content="iso")
            except Exception as exc:  # storage without content listing
                warnings.append(f"cannot list ISOs on '{storage}': {exc}")
                continue
            if vol not in {item.get("volid", "").split(":", 1)[-1] for item in content}:
                errors.append(f"ISO '{volid}' is missing on node {node}")

    interfaces = {item["iface"] for item in client.get(f"/nodes/{node}/network")}
    for spec in specs:
        for bridge in spec["requirements"]["bridges"]:
            if bridge not in interfaces:
                errors.append(f"bridge '{bridge}' does not exist on node {node}")

    in_use = {int(vm["vmid"]) for vm in client.get(f"/nodes/{node}/qemu")}
    for spec in specs:
        vmid = _vmid_of(spec, vmid_map)
        if vmid in in_use and not force:
            errors.append(f"vmid {vmid} already exists on node {node} (use --force to replace it)")

    for spec in specs:
        for key, value in spec["dropped"].items():
            if key.startswith("usb"):
                warnings.append(f"{spec['name']}: not recreating {key}={value} (physical device)")

    return errors, warnings


def create_one(client, node: str, spec: dict, vmid: int) -> str:
    """Create one VM and wait for qmcreate to finish (it is asynchronous)."""
    params = create_params(spec, vmid=vmid)
    upid = client.post(f"/nodes/{node}/qemu", **params)
    exitstatus = client.wait_task(node, str(upid))
    if exitstatus != "OK":
        raise RuntimeError(f"create of vmid {vmid} failed: {exitstatus}")
    return str(upid)


def destroy_one(client, node: str, vmid: int) -> str:
    """Stop the VM if it is running, then destroy it (qmdestroy is asynchronous)."""
    for vm in client.get(f"/nodes/{node}/qemu"):
        if int(vm["vmid"]) == int(vmid) and vm.get("status") == "running":
            upid = client.post(f"/nodes/{node}/qemu/{vmid}/status/stop")
            exitstatus = client.wait_task(node, str(upid))
            if exitstatus != "OK":
                raise RuntimeError(f"stop of vmid {vmid} failed: {exitstatus}")
    upid = client.delete(f"/nodes/{node}/qemu/{vmid}", purge=1,
                         **{"destroy-unreferenced-disks": 1})
    exitstatus = client.wait_task(node, str(upid))
    if exitstatus != "OK":
        raise RuntimeError(f"destroy of vmid {vmid} failed: {exitstatus}")
    return str(upid)


def apply(client, node: str, specs: list[dict], vmid_map: dict[int, int] | None = None,
          force: bool = False, start: bool = False, log=print) -> list[int]:
    errors, warnings = preflight(client, node, specs, vmid_map=vmid_map, force=force)
    for warning in warnings:
        log(f"warning: {warning}")
    if errors:
        raise PreflightError(errors)

    created: list[int] = []
    for spec in specs:
        vmid = _vmid_of(spec, vmid_map)
        if force:
            destroy_one(client, node, vmid)
            log(f"destroyed existing vmid {vmid}")
        result = create_one(client, node, spec, vmid)
        log(f"created vmid {vmid} ({spec['name']}) -> {result}")
        created.append(vmid)
        if start:
            upid = client.post(f"/nodes/{node}/qemu/{vmid}/status/start")
            exitstatus = client.wait_task(node, upid)
            log(f"  start vmid {vmid}: {exitstatus}")
            if exitstatus != "OK":
                raise RuntimeError(f"start of vmid {vmid} failed: {exitstatus}")
    return created


def verify(client, node: str, specs: list[dict],
           vmid_map: dict[int, int] | None = None) -> dict[int, list[str]]:
    report: dict[int, list[str]] = {}
    for spec in specs:
        vmid = _vmid_of(spec, vmid_map)
        live = client.get(f"/nodes/{node}/qemu/{vmid}/config")
        ignored = set(spec["dropped"]) | NON_REPRODUCIBLE
        live_cmp = {k: v for k, v in live.items() if k not in ignored}
        report[vmid] = diff_config(spec, live_cmp)
    return report


def select_specs(specs: list[dict], only: str | None) -> list[dict]:
    """Filter specs by VMID or name ('winvm,104'), for a partial rebuild."""
    if not only:
        return specs
    wanted = {item.strip() for item in only.split(",") if item.strip()}
    chosen = [spec for spec in specs
              if str(spec["vmid"]) in wanted or spec["name"] in wanted]
    missing = wanted - {str(spec["vmid"]) for spec in chosen} - {spec["name"] for spec in chosen}
    if missing:
        raise SystemExit(f"--only: no such VM in the definitions file: {', '.join(sorted(missing))}")
    return chosen


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["plan", "apply", "verify", "destroy"])
    ap.add_argument("--defs", default="vms.json")
    ap.add_argument("--node", default=None)
    ap.add_argument("--vmid-map", default="", help="e.g. 101:301,103:303 (for test builds)")
    ap.add_argument("--only", default=None, help="only these VMs, by name or vmid (comma-separated)")
    ap.add_argument("--force", action="store_true", help="delete an existing VM with the same vmid")
    ap.add_argument("--start", action="store_true", help="start each VM after creating it")
    ap.add_argument("--yes", action="store_true", help="required by destroy")
    args = ap.parse_args(argv)

    doc = load_defs(args.defs)
    specs = select_specs(doc["vms"], args.only)
    vmid_map = {}
    if args.vmid_map:
        for pair in args.vmid_map.split(","):
            old, _, new = pair.partition(":")
            vmid_map[int(old)] = int(new)

    client = PVE()
    node = args.node or client.node()

    if args.command == "plan":
        for spec in specs:
            vmid = _vmid_of(spec, vmid_map)
            print(f"vmid {vmid}  name={spec['name']}")
            for key in sorted(create_params(spec, vmid=vmid)):
                if key == "vmid":
                    continue
                print(f"    {key}={create_params(spec, vmid=vmid)[key]}")
        return 0

    if args.command == "apply":
        created = apply(client, node, specs, vmid_map=vmid_map, force=args.force, start=args.start)
        print(f"created {len(created)} VM(s): {', '.join(map(str, created))}")
        report = verify(client, node, specs, vmid_map=vmid_map)
        return _print_report(report)

    if args.command == "verify":
        report = verify(client, node, specs, vmid_map=vmid_map)
        return _print_report(report)

    if args.command == "destroy":
        if not args.yes:
            print("refusing to destroy without --yes", file=sys.stderr)
            return 2
        for spec in specs:
            vmid = _vmid_of(spec, vmid_map)
            destroy_one(client, node, vmid)
            print(f"destroyed vmid {vmid}")
        return 0

    return 2


def _print_report(report: dict[int, list[str]]) -> int:
    failed = 0
    for vmid, drift in report.items():
        if drift:
            failed += 1
            print(f"vmid {vmid}: {len(drift)} difference(s)")
            for line in drift:
                print(f"    {line}")
        else:
            print(f"vmid {vmid}: identical to definitions")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
