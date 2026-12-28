"""Install k3s on the provisioned VMs over SSH and fetch a kubeconfig.

    python3 bootstrap.py install      # k3s server first, then agents; waits for Ready
    python3 bootstrap.py check        # node readiness from the server (exit 1 if not 3/3)
    python3 bootstrap.py kubeconfig   # write ~/.kube/config from the server's k3s.yaml
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

import k8sdefs
from pve_client import load_env

SSH_OPTS = ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=5"]


def ssh(host: str, user: str, script: str, runner=subprocess.run) -> str:
    """Run a shell script as root on the guest (script on stdin, so no secret in argv)."""
    result = runner(["ssh", *SSH_OPTS, f"{user}@{host}", "sudo -n bash -s"],
                    input=script, text=True, capture_output=True)
    if result.returncode != 0:
        raise RuntimeError(
            f"ssh {user}@{host} failed ({result.returncode}): {result.stderr.strip()}")
    return result.stdout


def forget_host_keys(defs: dict, runner=subprocess.run) -> None:
    """Rebuilt VMs get fresh SSH host keys: drop stale known_hosts entries first."""
    for spec in defs["nodes"]:
        runner(["ssh-keygen", "-R", spec["ip"]], text=True, capture_output=True)


def wait_ssh(host: str, user: str, runner=subprocess.run, timeout_s: int = 240,
             interval_s: int = 5, sleep=time.sleep, log=print) -> None:
    deadline = time.time() + timeout_s
    last = ""
    while time.time() < deadline:
        result = runner(["ssh", *SSH_OPTS, f"{user}@{host}", "true"],
                        text=True, capture_output=True)
        if result.returncode == 0:
            return
        last = " ".join((result.stderr or "").split())[:160]
        log(f"  waiting for ssh on {host} ({last or 'no answer'})")
        sleep(interval_s)
    raise TimeoutError(f"no ssh on {host} after {timeout_s}s: {last}")


def token_from_env(env_path: str | None = None) -> str:
    env = load_env() if env_path is None else load_env(env_path)
    token = env.get("K3S_TOKEN")
    if not token:
        raise SystemExit("K3S_TOKEN is missing from .env — add: "
                         "K3S_TOKEN=$(openssl rand -hex 32)")
    return token


def node_script(defs: dict, node: dict, token: str) -> str:
    version = defs["k3s"]["version"]
    server = k8sdefs.server_node(defs)
    guard = (
        "set -eu\n"
        "if command -v k3s >/dev/null 2>&1; then\n"
        "  echo 'k3s already installed'\n"
        "  exit 0\n"
        "fi\n"
    )
    if node["role"] == "server":
        exec_line = (f"INSTALL_K3S_VERSION='{version}' K3S_TOKEN='{token}' sh -s - server "
                     f"--write-kubeconfig-mode 0644 --tls-san {server['ip']}")
    else:
        exec_line = (f"INSTALL_K3S_VERSION='{version}' K3S_TOKEN='{token}' sh -s - agent "
                     f"--server https://{server['ip']}:6443")
    return guard + f"curl -sfL https://get.k3s.io | {exec_line}\n"


def node_rows(host: str, user: str, runner=subprocess.run) -> list[str]:
    out = ssh(host, user, "k3s kubectl get nodes --no-headers 2>/dev/null || true\n", runner)
    return [line for line in out.splitlines() if line.strip()]


def wait_nodes_ready(host: str, user: str, expected: set[str], runner=subprocess.run,
                     timeout_s: int = 300, interval_s: int = 10,
                     sleep=time.sleep, log=print) -> list[str]:
    deadline = time.time() + timeout_s
    rows: list[str] = []
    while time.time() < deadline:
        rows = node_rows(host, user, runner)
        ready = {cols[0] for cols in (row.split() for row in rows)
                 if len(cols) > 1 and cols[1] == "Ready"}
        if expected <= ready:
            return rows
        log(f"  waiting for {sorted(expected - ready)} to be Ready")
        sleep(interval_s)
    raise TimeoutError(f"nodes not Ready after {timeout_s}s: expected {sorted(expected)}")


def install(defs: dict, token: str, runner=subprocess.run, log=print) -> list[str]:
    server = k8sdefs.server_node(defs)
    user = defs["template"]["ciuser"]
    version = defs["k3s"]["version"]
    forget_host_keys(defs, runner)
    log(f"waiting for ssh on {server['name']} ({server['ip']})")
    wait_ssh(server["ip"], user, runner, log=log)
    log(f"installing k3s {version} server on {server['name']}")
    ssh(server["ip"], user, node_script(defs, server, token), runner)
    wait_nodes_ready(server["ip"], user, {server["name"]}, runner, log=log)
    for spec in defs["nodes"]:
        if spec["role"] != "agent":
            continue
        log(f"waiting for ssh on {spec['name']} ({spec['ip']})")
        wait_ssh(spec["ip"], user, runner, log=log)
        log(f"installing k3s {version} agent on {spec['name']}")
        ssh(spec["ip"], user, node_script(defs, spec, token), runner)
    expected = {spec["name"] for spec in defs["nodes"]}
    rows = wait_nodes_ready(server["ip"], user, expected, runner, log=log)
    for row in rows:
        log("  " + row)
    return rows


def kubeconfig_text(server_ip: str, yaml_text: str) -> str:
    return yaml_text.replace("https://127.0.0.1:6443", f"https://{server_ip}:6443")


def fetch_kubeconfig(defs: dict, runner=subprocess.run) -> str:
    server = k8sdefs.server_node(defs)
    user = defs["template"]["ciuser"]
    text = ssh(server["ip"], user, "cat /etc/rancher/k3s/k3s.yaml\n", runner)
    return kubeconfig_text(server["ip"], text)


def write_kubeconfig(defs: dict, out_path: str = "~/.kube/config", runner=subprocess.run,
                     log=print) -> str:
    text = fetch_kubeconfig(defs, runner)
    out = os.path.expanduser(out_path)
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    if os.path.exists(out):
        os.replace(out, out + ".bak")
        log(f"previous kubeconfig kept at {out}.bak")
    with open(out, "w") as fh:
        fh.write(text)
    os.chmod(out, 0o600)
    log(f"wrote {out} (server https://{k8sdefs.server_node(defs)['ip']}:6443)")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["install", "check", "kubeconfig"])
    ap.add_argument("--defs", default=k8sdefs.DEFAULT_DEFS)
    ap.add_argument("--out", default="~/.kube/config")
    args = ap.parse_args(argv)

    defs = k8sdefs.load(args.defs)
    server = k8sdefs.server_node(defs)
    user = defs["template"]["ciuser"]

    if args.command == "install":
        install(defs, token_from_env())
        return 0
    if args.command == "check":
        rows = node_rows(server["ip"], user)
        for row in rows:
            print(row)
        ready = [r for r in rows if len(r.split()) > 1 and r.split()[1] == "Ready"]
        expected = len(defs["nodes"])
        print(f"{len(ready)}/{expected} nodes Ready")
        return 0 if len(ready) == expected else 1
    if args.command == "kubeconfig":
        write_kubeconfig(defs, out_path=args.out)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
