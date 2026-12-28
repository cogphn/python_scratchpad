"""Definitions for the k3s observability-lab cluster on Proxmox, and the
parameter translation for the PVE API."""

from __future__ import annotations

import json
import os
import urllib.parse

DEFAULT_DEFS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "k8s.json")


def load(path: str = DEFAULT_DEFS) -> dict:
    with open(path) as fh:
        return json.load(fh)


def ssh_pubkey(defs: dict) -> str:
    path = os.path.expanduser(defs["template"]["ssh_key_path"])
    with open(path) as fh:
        return fh.read().strip()


def server_node(defs: dict) -> dict:
    for node in defs["nodes"]:
        if node["role"] == "server":
            return node
    raise ValueError("no node with role 'server' in definitions")


def template_create_params(defs: dict, pubkey: str) -> dict:
    """Parameters for POST /nodes/{node}/qemu that build the cloud-init template.

    scsi0 imports the Ubuntu cloud image straight from the 'import' storage; the
    size in 'scsi0' is 0 (take the image size) and the disk is resized afterwards.
    """
    t = defs["template"]
    image = defs["image"]
    return {
        "vmid": str(t["vmid"]),
        "name": t["name"],
        "ostype": t["ostype"],
        "cores": str(t["cores"]),
        "memory": str(t["memory"]),
        "cpu": t["cpu"],
        "scsihw": "virtio-scsi-single",
        "scsi0": (f"{t['disk_storage']}:0,import-from={image['volid']},"
                  f"discard=on,iothread=1,ssd=1"),
        "ide2": f"{t['cloudinit_storage']}:cloudinit",
        "net0": f"virtio,bridge={t['bridge']}",
        "agent": "1",
        "serial0": "socket",
        "boot": "order=scsi0",
        "ciuser": t["ciuser"],
        "citype": "nocloud",
        "nameserver": defs["network"]["nameserver"],
        "sshkeys": urllib.parse.quote(pubkey, safe=""),
    }


def node_ipconfig(defs: dict, node: dict) -> str:
    net = defs["network"]
    return f"ip={node['ip']}/{net['prefixlen']},gw={net['gateway']}"


def node_config_params(defs: dict, node: dict) -> dict:
    """Per-clone config written with PUT /nodes/{node}/qemu/{vmid}/config."""
    return {
        "ipconfig0": node_ipconfig(defs, node),
        "description": f"k3s {node['role']} ({node['name']}) for the observability lab",
    }


def node_expected_config(defs: dict, node: dict) -> dict:
    """The scalar keys that verify compares between a live VM and the definitions."""
    t = defs["template"]
    return {
        "name": node["name"],
        "cores": str(t["cores"]),
        "memory": str(t["memory"]),
        "cpu": t["cpu"],
        "ostype": t["ostype"],
        "scsihw": "virtio-scsi-single",
        "ciuser": t["ciuser"],
        "nameserver": defs["network"]["nameserver"],
        "citype": "nocloud",
        "boot": "order=scsi0",
        "ipconfig0": node_ipconfig(defs, node),
    }


def check_live_node(defs: dict, node: dict, live: dict) -> list[str]:
    """Drift between a live VM config and the definitions for one node."""
    drift = [f"{key}: expected {want!r}, live has {live.get(key)!r}"
             for key, want in node_expected_config(defs, node).items()
             if str(live.get(key)) != want]

    want_disk = (defs["template"]["disk_storage"], f"{defs['template']['disk_gb']}G")
    first, *rest = str(live.get("scsi0", "")).split(",")
    storage, _, _vol = first.partition(":")
    size = next((item.partition("=")[2] for item in rest if item.startswith("size=")), None)
    if (storage, size) != want_disk:
        drift.append(f"scsi0: expected {want_disk}, live has {(storage, size)}")

    net0 = str(live.get("net0", ""))
    if not net0.split(",")[0].startswith("virtio") or f"bridge={defs['template']['bridge']}" not in net0:
        drift.append(f"net0: expected virtio on {defs['template']['bridge']}, live has {net0!r}")

    ide2 = str(live.get("ide2", ""))
    ci_storage = defs["template"]["cloudinit_storage"]
    if not ide2.startswith(f"{ci_storage}:") or "cloudinit" not in ide2:
        drift.append(f"ide2: expected a cloud-init drive on {ci_storage}, live has {ide2!r}")
    return drift
