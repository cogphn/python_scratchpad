"""One interface to tear down and rebuild the lab stacks (k3s, windows).

    python3 lab.py list                 # stacks, definitions, what is live
    python3 lab.py status [stack]       # member VMs, state, drift vs definitions
    python3 lab.py up <stack>           # build/start a stack
    python3 lab.py down <stack>         # tear a stack down
    python3 lab.py rebuild <stack>      # down, then up
    python3 lab.py verify [stack]       # drift only; exit 1 on drift

Destructive verbs (down, rebuild) ask you to type the stack name; --yes skips the
prompt for scripts. --dry-run prints the steps and changes nothing.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys

import bootstrap
import k8sdefs
import provision
import recreate
from pve_client import PVE

WINDOWS_DEFS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vms.json")
STACKS = ("k3s", "windows")


# -- stack registry ---------------------------------------------------------

def stack_members(stack: str) -> list[dict]:
    if stack == "k3s":
        defs = k8sdefs.load()
        t = defs["template"]
        members = [{"vmid": int(t["vmid"]), "name": t["name"], "role": "template"}]
        members += [{"vmid": int(n["vmid"]), "name": n["name"], "role": n["role"]}
                    for n in defs["nodes"]]
        return members
    if stack == "windows":
        doc = recreate.load_defs(WINDOWS_DEFS)
        return [{"vmid": int(v["vmid"]), "name": v["name"], "role": "windows"}
                for v in doc["vms"]]
    raise SystemExit(f"unknown stack '{stack}' (known: {', '.join(STACKS)})")


def defs_file(stack: str) -> str:
    return "k8s.json" if stack == "k3s" else "vms.json"


def up_description(stack: str) -> list[str]:
    if stack == "k3s":
        defs = k8sdefs.load()
        t = defs["template"]
        nodes = ", ".join(str(n["vmid"]) for n in defs["nodes"])
        return [
            f"ensure 'import' content and the Ubuntu image on '{defs['image']['storage']}'",
            f"create template {t['vmid']} ({t['name']}), clone and start {nodes}",
            f"install k3s {defs['k3s']['version']} over SSH",
            "write ~/.kube/config",
            "ensure the weekly backup job",
        ]
    doc = recreate.load_defs(WINDOWS_DEFS)
    members = ", ".join(f"{v['vmid']} {v['name']}" for v in doc["vms"])
    return [f"create and start {members} (empty disks, boot the installer)"]


def down_description(stack: str) -> list[str]:
    members = sorted(stack_members(stack), key=lambda m: m["role"] == "template")
    listing = ", ".join(f"{m['vmid']} {m['name']}" for m in members)
    if stack == "k3s":
        return [f"stop and destroy {listing} if present",
                "remove the weekly vzdump job for 111,112,113 if present"]
    return [f"stop and destroy {listing} if present",
            "rebuilt VMs get empty disks and boot the installer"]


def _existing(client, node: str, stack: str) -> list[int]:
    in_use = {int(vm["vmid"]) for vm in client.get(f"/nodes/{node}/qemu")}
    return [m["vmid"] for m in stack_members(stack) if m["vmid"] in in_use]


def other_deployed(client, node: str, stack: str) -> dict[str, list[int]]:
    """The stacks other than 'stack' that have member VMs on the host."""
    return {other: _existing(client, node, other)
            for other in STACKS if other != stack and _existing(client, node, other)}


def _refuse_other_stack(client, node: str, stack: str, out) -> bool:
    """One stack at a time: refuse to deploy while another stack is deployed."""
    blockers = other_deployed(client, node, stack)
    for other, vmids in blockers.items():
        out(f"error: stack '{other}' is deployed on {node} (vmids {vmids}); "
            f"tear it down first: python3 lab.py down {other}")
    return bool(blockers)


# -- read-only commands -----------------------------------------------------

def verify_stack(client, node: str, stack: str) -> dict[int, list[str]]:
    if stack == "k3s":
        return provision.verify(client, node, k8sdefs.load())
    doc = recreate.load_defs(WINDOWS_DEFS)
    inventory = {int(vm["vmid"]): vm for vm in client.get(f"/nodes/{node}/qemu")}
    report: dict[int, list[str]] = {}
    present = []
    for spec in doc["vms"]:
        vmid = int(spec["vmid"])
        if vmid not in inventory:
            report[vmid] = [f"vmid {vmid} does not exist"]
        else:
            present.append(spec)
    if present:
        report.update(recreate.verify(client, node, present))
    return report


def status_lines(client, node: str, stack: str) -> tuple[list[str], dict[int, list[str]]]:
    inventory = {int(vm["vmid"]): vm for vm in client.get(f"/nodes/{node}/qemu")}
    report = verify_stack(client, node, stack)
    members = stack_members(stack)
    present = sum(1 for m in members if m["vmid"] in inventory)
    lines = [f"{stack} ({defs_file(stack)}): {present}/{len(members)} present on {node}"]
    for m in members:
        vm = inventory.get(m["vmid"])
        if vm is None:
            state, verdict = "absent", "absent"
        else:
            state = str(vm.get("status", "?"))
            if vm.get("template"):
                state += ", template"
            drift = report.get(m["vmid"], [])
            verdict = "ok" if not drift else f"{len(drift)} difference(s)"
        lines.append(f"  vmid {m['vmid']:>4}  {m['name']:<12} {m['role']:<9} {state:<18} {verdict}")
    return lines, report


# -- confirmation -----------------------------------------------------------

# -- build / teardown -------------------------------------------------------

def up_k3s(client, node: str, runner=subprocess.run, token: str | None = None,
           kubeconfig_path: str = "~/.kube/config", log=print) -> None:
    defs = k8sdefs.load()
    for action in provision.prep(client, node, defs, log=log):
        log(action)
    provision.apply(client, node, defs, pubkey=k8sdefs.ssh_pubkey(defs), log=log)
    if token is None:
        token = bootstrap.token_from_env()
    bootstrap.install(defs, token, runner=runner, log=log)
    bootstrap.write_kubeconfig(defs, out_path=kubeconfig_path, runner=runner, log=log)
    provision.ensure_backup_job(client, defs, log=log)


def up_windows(client, node: str, log=print) -> list[int]:
    doc = recreate.load_defs(WINDOWS_DEFS)
    created = recreate.apply(client, node, doc["vms"], start=True, log=log)
    log(f"created {len(created)} VM(s): {', '.join(map(str, created))}")
    return created


def down_k3s(client, node: str, log=print) -> list[int]:
    defs = k8sdefs.load()
    destroyed = provision.destroy(client, node, defs, log=log)
    provision.remove_backup_job(client, defs, log=log)
    return destroyed


def down_windows(client, node: str, log=print) -> list[int]:
    doc = recreate.load_defs(WINDOWS_DEFS)
    inventory = {int(vm["vmid"]): vm for vm in client.get(f"/nodes/{node}/qemu")}
    destroyed: list[int] = []
    for spec in doc["vms"]:
        vmid = int(spec["vmid"])
        if vmid in inventory:
            recreate.destroy_one(client, node, vmid)
            log(f"destroyed vmid {vmid}")
            destroyed.append(vmid)
    return destroyed


def confirm(stack: str, lines: list[str], verb: str, yes: bool = False,
            input_fn=input, interactive: bool = True, out=print) -> bool:
    out(f"About to {verb} stack '{stack}':")
    for line in lines:
        out(f"  {line}")
    if yes:
        return True
    if not interactive:
        out("refusing: no terminal to confirm on and --yes was not given")
        return False
    if input_fn(f"type the stack name '{stack}' to confirm: ").strip() != stack:
        out("not confirmed; nothing changed")
        return False
    return True


# -- CLI --------------------------------------------------------------------

def main(argv: list[str] | None = None, client=None, runner=subprocess.run,
         input_fn=input, interactive: bool | None = None, out=print,
         kubeconfig_path: str = "~/.kube/config") -> int:
    ap = argparse.ArgumentParser(prog="lab.py", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", nargs="?", choices=["list", "status", "verify", "up", "down", "rebuild"])
    ap.add_argument("stack", nargs="?", choices=list(STACKS))
    ap.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    ap.add_argument("--dry-run", action="store_true", help="print the steps, change nothing")
    ap.add_argument("--node", default=None)
    args = ap.parse_args(argv)

    if args.command is None:
        ap.print_help()
        return 0
    if interactive is None:
        interactive = sys.stdin.isatty()
    if client is None:
        client = PVE()
    node = args.node or k8sdefs.load().get("node") or client.node()

    if args.command == "list":
        for stack in STACKS:
            lines, _ = status_lines(client, node, stack)
            members = stack_members(stack)
            out(lines[0])
            out("  " + ", ".join(f"vmid {m['vmid']} {m['name']} ({m['role']})" for m in members))
        return 0

    if args.command in ("status", "verify") and args.stack is None:
        stacks = list(STACKS)
    elif args.stack is None:
        out(f"error: a stack is required: {', '.join(STACKS)}")
        return 2
    else:
        stacks = [args.stack]

    if args.command == "status":
        for stack in stacks:
            lines, _ = status_lines(client, node, stack)
            for line in lines:
                out(line)
        return 0

    if args.command == "verify":
        failed = 0
        for stack in stacks:
            report = verify_stack(client, node, stack)
            for vmid, drift in report.items():
                if drift:
                    failed += 1
                    out(f"{stack} vmid {vmid}: {len(drift)} difference(s)")
                    for line in drift:
                        out(f"    {line}")
                else:
                    out(f"{stack} vmid {vmid}: identical to definitions")
        return 1 if failed else 0

    stack = stacks[0]

    if args.command == "up":
        lines = up_description(stack)
        if args.dry_run:
            out(f"About to build stack '{stack}' (dry-run: nothing changed):")
            for line in lines:
                out(f"  {line}")
            return 0
        existing = _existing(client, node, stack)
        if existing:
            out(f"error: stack '{stack}' already exists on {node} (vmids {existing}); "
                f"use: python3 lab.py rebuild {stack}")
            return 1
        if _refuse_other_stack(client, node, stack, out):
            return 1
        try:
            if stack == "k3s":
                up_k3s(client, node, runner=runner, kubeconfig_path=kubeconfig_path, log=out)
            else:
                up_windows(client, node, log=out)
        except (provision.PreflightError, recreate.PreflightError) as exc:
            for error in exc.errors:
                out(f"error: {error}")
            return 1
        out(f"stack '{stack}' is up")
        return 0

    if args.command in ("down", "rebuild"):
        verb = "tear down" if args.command == "down" else "tear down and rebuild"
        lines = down_description(stack)
        if args.command == "rebuild":
            lines = lines + up_description(stack)
        if args.dry_run:
            out(f"About to {verb} stack '{stack}' (dry-run: nothing changed):")
            for line in lines:
                out(f"  {line}")
            return 0
        if args.command == "rebuild" and _refuse_other_stack(client, node, stack, out):
            return 1
        if not confirm(stack, lines, verb, yes=args.yes, input_fn=input_fn,
                       interactive=interactive, out=out):
            return 2
        if stack == "k3s":
            down_k3s(client, node, log=out)
            if args.command == "rebuild":
                up_k3s(client, node, runner=runner, kubeconfig_path=kubeconfig_path, log=out)
        else:
            down_windows(client, node, log=out)
            if args.command == "rebuild":
                up_windows(client, node, log=out)
        out(f"stack '{stack}' is {'down' if args.command == 'down' else 'rebuilt'}")
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
