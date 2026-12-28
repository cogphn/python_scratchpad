"""Provision the k3s observability-lab VMs on Proxmox from a cloud-init template.

    python3 provision.py plan                 # show image, template and nodes
    python3 provision.py prep                 # enable 'import' content, download the Ubuntu image
    python3 provision.py apply                # build template 110, clone and start 111-113
    python3 provision.py verify               # compare live VMs to k8s.json (exit 1 on drift)
    python3 provision.py backup               # create the weekly vzdump job (idempotent)
    python3 provision.py destroy --yes        # destroy 111-113 then the template 110
"""

from __future__ import annotations

import argparse
import sys

import k8sdefs
from pve_client import PVE


class PreflightError(RuntimeError):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def _wait(client, node: str, result) -> str:
    """Wait for an async PVE task (a UPID) and require exitstatus OK."""
    exitstatus = client.wait_task(node, str(result), timeout_s=1800)
    if exitstatus != "OK":
        raise RuntimeError(f"task failed: {exitstatus}")
    return exitstatus


def find_storage(client, node: str, name: str) -> dict | None:
    for entry in client.get(f"/nodes/{node}/storage"):
        if entry.get("storage") == name:
            return entry
    return None


def image_present(client, node: str, defs: dict) -> bool:
    image = defs["image"]
    content = client.get(f"/nodes/{node}/storage/{image['storage']}/content", content="import")
    return any(item.get("volid") == image["volid"] for item in content)


def preflight(client, node: str, defs: dict, force: bool = False) -> tuple[list[str], list[str]]:
    """Everything the host must have before apply writes anything. Errors block."""
    errors: list[str] = []
    warnings: list[str] = []
    image = defs["image"]
    t = defs["template"]

    image_storage = find_storage(client, node, image["storage"])
    if image_storage is None:
        errors.append(f"storage '{image['storage']}' does not exist on node {node}")
    elif not image_storage.get("active"):
        errors.append(f"storage '{image['storage']}' is not active on node {node}")
    elif "import" not in str(image_storage.get("content", "")).split(","):
        errors.append(f"storage '{image['storage']}' is not configured for content 'import' (run prep)")
    elif not image_present(client, node, defs):
        errors.append(f"image '{image['volid']}' is not on '{image['storage']}' (run prep)")

    disk_storage = find_storage(client, node, t["disk_storage"])
    if disk_storage is None:
        errors.append(f"storage '{t['disk_storage']}' does not exist on node {node}")
    elif not disk_storage.get("active"):
        errors.append(f"storage '{t['disk_storage']}' is not active on node {node}")
    elif "images" not in str(disk_storage.get("content", "")).split(","):
        errors.append(f"storage '{t['disk_storage']}' cannot hold images (content={disk_storage.get('content')})")

    interfaces = {item["iface"]: item for item in client.get(f"/nodes/{node}/network")}
    if t["bridge"] not in interfaces:
        errors.append(f"bridge '{t['bridge']}' does not exist on node {node}")

    ips = [spec["ip"] for spec in defs["nodes"]]
    if len(set(ips)) != len(ips):
        errors.append(f"node IPs are not unique: {ips}")
    host_ips = {item.get("address") for item in interfaces.values() if item.get("address")}
    for ip in ips:
        if ip in host_ips:
            errors.append(f"node IP {ip} is already an address of node {node}")

    in_use = {int(vm["vmid"]) for vm in client.get(f"/nodes/{node}/qemu")}
    wanted = [int(t["vmid"])] + [int(spec["vmid"]) for spec in defs["nodes"]]
    for vmid in wanted:
        if vmid in in_use and not force:
            errors.append(f"vmid {vmid} already exists on node {node} (use --force to replace it)")
    return errors, warnings


def prep(client, node: str, defs: dict, log=print) -> list[str]:
    """Add 'import' to the image storage's content types and download the image."""
    actions: list[str] = []
    image = defs["image"]

    entry = find_storage(client, node, image["storage"])
    if entry is None:
        raise PreflightError([f"storage '{image['storage']}' does not exist on node {node}"])
    content = [c.strip() for c in str(entry.get("content", "")).split(",") if c.strip()]
    if "import" not in content:
        new_content = content + ["import"]
        client.put(f"/storage/{image['storage']}", content=",".join(new_content))
        actions.append(f"added 'import' to storage '{image['storage']}' ({','.join(new_content)})")

    if image_present(client, node, defs):
        actions.append(f"image {image['volid']} already present")
        return actions

    upid = client.post(
        f"/nodes/{node}/storage/{image['storage']}/download-url",
        url=image["url"], content="import", filename=image["filename"],
        checksum=image["sha256"], **{"checksum-algorithm": "sha256"})
    _wait(client, node, upid)
    if not image_present(client, node, defs):
        raise RuntimeError(f"image {image['volid']} missing after download")
    actions.append(f"downloaded {image['url']} -> {image['volid']}")
    return actions


def build_template(client, node: str, defs: dict, pubkey: str, log=print) -> int:
    """Create the cloud-init template VM, resize its disk and convert it to a template."""
    t = defs["template"]
    params = k8sdefs.template_create_params(defs, pubkey)
    upid = client.post(f"/nodes/{node}/qemu", **params)
    _wait(client, node, upid)
    log(f"created template vmid {t['vmid']} ({t['name']}) -> {upid}")

    client.put(f"/nodes/{node}/qemu/{t['vmid']}/resize",
               disk="scsi0", size=f"{t['disk_gb']}G")
    log(f"resized scsi0 to {t['disk_gb']}G")

    upid = client.post(f"/nodes/{node}/qemu/{t['vmid']}/template")
    _wait(client, node, upid)
    log(f"converted vmid {t['vmid']} to template")
    return int(t["vmid"])


def clone_nodes(client, node: str, defs: dict, log=print) -> list[int]:
    t = defs["template"]
    created: list[int] = []
    for spec in defs["nodes"]:
        upid = client.post(f"/nodes/{node}/qemu/{t['vmid']}/clone",
                           newid=str(spec["vmid"]), name=spec["name"], full=1)
        _wait(client, node, upid)
        client.put(f"/nodes/{node}/qemu/{spec['vmid']}/config",
                   **k8sdefs.node_config_params(defs, spec))
        log(f"cloned vmid {spec['vmid']} ({spec['name']}) from {t['vmid']}, ip {spec['ip']}")
        created.append(int(spec["vmid"]))
    return created


def start_nodes(client, node: str, defs: dict, log=print) -> None:
    for spec in defs["nodes"]:
        upid = client.post(f"/nodes/{node}/qemu/{spec['vmid']}/status/start")
        exitstatus = _wait(client, node, upid)
        log(f"  start vmid {spec['vmid']}: {exitstatus}")


def destroy(client, node: str, defs: dict, log=print) -> list[int]:
    """Destroy nodes first (a template cannot go while clones depend on it), then template."""
    inventory = {int(vm["vmid"]): vm for vm in client.get(f"/nodes/{node}/qemu")}
    order = [int(spec["vmid"]) for spec in defs["nodes"]] + [int(defs["template"]["vmid"])]
    destroyed: list[int] = []
    for vmid in order:
        vm = inventory.get(vmid)
        if vm is None:
            continue
        if vm.get("status") == "running":
            upid = client.post(f"/nodes/{node}/qemu/{vmid}/status/stop")
            _wait(client, node, upid)
        upid = client.delete(f"/nodes/{node}/qemu/{vmid}", purge=1,
                             **{"destroy-unreferenced-disks": 1})
        _wait(client, node, upid)
        log(f"destroyed vmid {vmid}")
        destroyed.append(vmid)
    return destroyed


def apply(client, node: str, defs: dict, pubkey: str, force: bool = False,
          log=print) -> list[int]:
    errors, warnings = preflight(client, node, defs, force=force)
    for warning in warnings:
        log(f"warning: {warning}")
    if errors:
        raise PreflightError(errors)
    if force:
        destroy(client, node, defs, log=log)
    build_template(client, node, defs, pubkey, log=log)
    created = clone_nodes(client, node, defs, log=log)
    start_nodes(client, node, defs, log=log)
    return created


def _plan(defs: dict) -> int:
    image = defs["image"]
    t = defs["template"]
    print(f"image: {image['url']}")
    print(f"  -> {image['volid']} on '{image['storage']}' (sha256 {image['sha256']})")
    print(f"template: vmid {t['vmid']} {t['name']}, {t['cores']} vCPU, {t['memory']} MB, "
          f"{t['disk_gb']}G on {t['disk_storage']}, cloud-init on {t['cloudinit_storage']}, "
          f"bridge {t['bridge']}, cpu {t['cpu']}, user {t['ciuser']}, key {t['ssh_key_path']}")
    for spec in defs["nodes"]:
        print(f"node: vmid {spec['vmid']} {spec['name']} ({spec['role']}) {spec['ip']} — "
              f"clone of {t['vmid']} with ipconfig0={k8sdefs.node_ipconfig(defs, spec)}")
    print(f"k3s: {defs['k3s']['version']}")
    return 0


def verify(client, node: str, defs: dict) -> dict[int, list[str]]:
    report: dict[int, list[str]] = {}
    inventory = {int(vm["vmid"]): vm for vm in client.get(f"/nodes/{node}/qemu")}
    t = defs["template"]
    tvmid = int(t["vmid"])
    vm = inventory.get(tvmid)
    if vm is None:
        report[tvmid] = [f"template vmid {tvmid} does not exist"]
    elif not vm.get("template"):
        report[tvmid] = [f"vmid {tvmid} is not a template"]
    else:
        report[tvmid] = []

    for spec in defs["nodes"]:
        vmid = int(spec["vmid"])
        if vmid not in inventory:
            report[vmid] = [f"vmid {vmid} does not exist"]
            continue
        live = client.get(f"/nodes/{node}/qemu/{vmid}/config")
        drift = k8sdefs.check_live_node(defs, spec, live)
        if inventory[vmid].get("status") != "running":
            drift.append(f"status: expected 'running', live has {inventory[vmid].get('status')!r}")
        report[vmid] = drift
    return report


def ensure_backup_job(client, defs: dict, log=print) -> str:
    """Weekly vzdump of the three nodes to 'local'; no-op when a matching job exists."""
    vmids = ",".join(str(spec["vmid"]) for spec in defs["nodes"])
    for job in client.get("/cluster/backup"):
        if str(job.get("vmid", "")) == vmids:
            log(f"backup job {job['id']} already covers {vmids}")
            return str(job["id"])
    client.post(
        "/cluster/backup", vmid=vmids, storage="local", schedule="sun 03:00",
        mode="snapshot", compress="zstd", **{"prune-backups": "keep-last=2"},
        enabled=1, comment="k3s observability lab VMs")
    for job in client.get("/cluster/backup"):
        if str(job.get("vmid", "")) == vmids:
            log(f"created backup job {job['id']} for {vmids} -> local (weekly, keep last 2)")
            return str(job["id"])
    raise RuntimeError("backup job was not created")


def remove_backup_job(client, defs: dict, log=print) -> str | None:
    """Delete the weekly job for this cluster's nodes, if one exists."""
    vmids = ",".join(str(spec["vmid"]) for spec in defs["nodes"])
    for job in client.get("/cluster/backup"):
        if str(job.get("vmid", "")) == vmids:
            client.delete(f"/cluster/backup/{job['id']}")
            log(f"removed backup job {job['id']} for {vmids}")
            return str(job["id"])
    return None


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


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["plan", "prep", "apply", "verify", "backup", "destroy"])
    ap.add_argument("--defs", default=k8sdefs.DEFAULT_DEFS)
    ap.add_argument("--node", default=None)
    ap.add_argument("--force", action="store_true", help="destroy existing VMs first (apply)")
    ap.add_argument("--yes", action="store_true", help="required by destroy")
    args = ap.parse_args(argv)

    defs = k8sdefs.load(args.defs)
    if args.command == "plan":
        return _plan(defs)

    client = PVE()
    node = args.node or defs.get("node") or client.node()

    if args.command == "prep":
        for action in prep(client, node, defs):
            print(action)
        return 0

    if args.command == "apply":
        try:
            created = apply(client, node, defs, pubkey=k8sdefs.ssh_pubkey(defs),
                            force=args.force)
        except PreflightError as exc:
            for error in exc.errors:
                print(f"error: {error}", file=sys.stderr)
            return 1
        print(f"created {len(created)} VM(s): {', '.join(map(str, created))}")
        return _print_report(verify(client, node, defs))

    if args.command == "verify":
        return _print_report(verify(client, node, defs))

    if args.command == "backup":
        ensure_backup_job(client, defs)
        return 0

    if args.command == "destroy":
        if not args.yes:
            print("refusing to destroy without --yes", file=sys.stderr)
            return 2
        destroy(client, node, defs)
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
