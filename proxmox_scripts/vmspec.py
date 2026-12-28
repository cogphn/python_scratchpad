"""Translate a live Proxmox VM config into a reproducible spec, and back."""

from __future__ import annotations

import re

# Keys PVE maintains itself. They cannot be set on create and carry no
# meaning for a rebuilt VM.
NON_REPRODUCIBLE = {
    "digest",
    "meta",
    "parent",
    "snaptime",
    "vmstate",
    "running-machine",
    "running-qemu",
    "runningcpu",
    "running-nets-host-mtu",
    "lock",
    "pending",
}

# Keys that name a virtual disk or an ISO: ide0/ide2/sata0/scsi0/virtio0...
VOLUME_KEY = re.compile(r"^(?:ide|sata|scsi|virtio)\d+$")
# Keys naming an EFI vars disk or a TPM state disk.
SPECIAL_DISK = {"efidisk0": 1, "tpmstate0": 4}  # key -> size in MB
EMPHERERAL_PREFIX = ("unused",)


def parse_volume(value: str) -> dict:
    """Split 'zfs1:vm-101-disk-1,size=120G,iothread=1' into its parts.

    Returns {'storage': 'zfs1', 'vol': 'vm-101-disk-1', 'size': '120G',
             'options': {'iothread': '1'}} — 'size' is also left in options.
    """
    first, *rest = value.split(",")
    storage, _, vol = first.partition(":")
    options: dict[str, str] = {}
    for item in rest:
        if not item:
            continue
        key, _, val = item.partition("=")
        options[key] = val
    return {"storage": storage, "vol": vol, "size": options.get("size"), "options": options}


def is_volume_key(key: str) -> bool:
    return bool(VOLUME_KEY.match(key)) or key in SPECIAL_DISK


def is_cdrom(parsed: dict) -> bool:
    return parsed["options"].get("media") == "cdrom" or parsed["vol"].startswith("iso/")


def _options_without(parsed: dict, *drop: str) -> list[str]:
    return [f"{k}={v}" for k, v in parsed["options"].items() if k not in drop]


def to_create_value(key: str, value: str) -> str:
    """Turn a stored config value into the syntax POST /nodes/{node}/qemu wants.

    PVE stores volumes as '<storage>:<volname>,size=<n>'; it accepts
    '<storage>:<size>' on create and names the volume itself.
    """
    parsed = parse_volume(value)
    storage = parsed["storage"]

    if key in SPECIAL_DISK:
        # efidisk0/tpmstate0: size is fixed by efitype/version, PVE ignores it.
        parts = [f"{storage}:{SPECIAL_DISK[key]}"] + _options_without(parsed, "size")
        return ",".join(parts)

    if is_cdrom(parsed):
        # ISOs keep their file name; 'size' is derived from the file.
        parts = [f"{storage}:{parsed['vol']}"] + _options_without(parsed, "size")
        return ",".join(parts)

    size = parsed["size"] or ""
    gb = size[:-1] if size.endswith(("G", "g")) else size
    if not gb:
        raise ValueError(f"{key}={value}: disk volume without a size")
    parts = [f"{storage}:{gb}"] + _options_without(parsed, "size")
    return ",".join(parts)


def requirements(spec: dict) -> dict:
    """Everything the target host must already have for this spec.

    'disk_storages' must accept images, 'iso_storages' must hold ISO files;
    'storages' is the union, for reporting.
    """
    disk_storages: list[str] = []
    iso_storages: list[str] = []
    isos: list[str] = []
    bridges: list[str] = []
    for key, value in spec["config"].items():
        if is_volume_key(key):
            parsed = parse_volume(value)
            target = iso_storages if is_cdrom(parsed) else disk_storages
            if parsed["storage"] not in target:
                target.append(parsed["storage"])
            if is_cdrom(parsed):
                volid = f"{parsed['storage']}:{parsed['vol']}"
                if volid not in isos:
                    isos.append(volid)
        elif key.startswith("net"):
            for bridge in re.findall(r"bridge=([^,\s]+)", value):
                if bridge not in bridges:
                    bridges.append(bridge)
    storages = disk_storages + [s for s in iso_storages if s not in disk_storages]
    return {"storages": storages, "disk_storages": disk_storages,
            "iso_storages": iso_storages, "isos": isos, "bridges": bridges}


def build_spec(vmid: int, name: str, config: dict, drop_usb: bool = True) -> dict:
    """Normalize a live VM config (GET .../qemu/{vmid}/config) into a spec."""
    keep: dict[str, str] = {}
    dropped: dict[str, str] = {}
    for key, value in config.items():
        if key in NON_REPRODUCIBLE or key.startswith(EMPHERERAL_PREFIX):
            dropped[key] = value
        elif key.startswith("usb") and drop_usb:
            dropped[key] = value
        else:
            keep[key] = value
    spec = {"vmid": int(vmid), "name": name, "config": keep, "dropped": dropped}
    spec["requirements"] = requirements(spec)
    return spec


def create_params(spec: dict, vmid: int | None = None) -> dict:
    """Parameters for POST /nodes/{node}/qemu."""
    params: dict[str, str] = {"vmid": str(vmid if vmid is not None else spec["vmid"])}
    config = dict(spec["config"])
    if spec.get("name"):
        params["name"] = spec["name"]
    for key, value in config.items():
        if key == "name":
            continue
        params[key] = to_create_value(key, value) if is_volume_key(key) else str(value)
    return params


def _normalize(key: str, value: str) -> str:
    """A value that compares equal across a re-create (volume names differ)."""
    if is_volume_key(key):
        parsed = parse_volume(value)
        if is_cdrom(parsed):
            return f"{parsed['storage']}:{parsed['vol']}"
        return f"{parsed['storage']}:{parsed['size']}"
    if key.startswith("net"):
        fields = {}
        for token in value.split(","):
            name, _, val = token.partition("=")
            fields[name] = val.upper() if name in ("e1000", "virtio", "vmxnet3", "rtl8139") else val
        return ",".join(f"{k}={fields[k]}" for k in sorted(fields))
    return str(value)


def diff_config(spec: dict, live_config: dict) -> list[str]:
    """Every key where the live VM differs from the spec. Empty list == identical."""
    drift: list[str] = []
    expected = {k: v for k, v in spec["config"].items() if k not in NON_REPRODUCIBLE}
    live_config = {k: v for k, v in live_config.items() if k not in NON_REPRODUCIBLE}
    for key in sorted(set(expected) | set(live_config)):
        want = expected.get(key)
        got = live_config.get(key)
        if want is None:
            drift.append(f"{key}: missing, live has {got!r}")
        elif got is None:
            drift.append(f"{key}: expected {want!r}, live is missing")
        elif _normalize(key, str(want)) != _normalize(key, str(got)):
            drift.append(f"{key}: expected {want!r}, live has {got!r}")
    return drift
