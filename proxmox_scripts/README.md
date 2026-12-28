# proxmox-scripts

Capture the hardware definition of Proxmox VMs and re-create them later, exactly.

The lab this was built for is three Windows VMs on Proxmox VE 9.1 (`delab`):

| vmid | name | guest | disks |
|---|---|---|---|
| 101 | winvm02 | Windows 11 | 120G on `zfs1` + EFI + TPM |
| 103 | winvm | Windows 11 | 120G on `zfs0` + EFI + TPM |
| 104 | winsrv | Windows Server (eval) | 80G on `zfs1`, SeaBIOS |

`vms.json` in this repository is their captured definition. If the lab ever has to be
rebuilt, that file is what you replay.

## What "re-create" means here

The script restores the **machine definition**: VMID, name, SMBIOS UUID, VM generation ID,
MAC addresses, firmware (OVMF/SeaBIOS), TPM state, machine type, CPU model, cores and RAM,
disk sizes and the storage they live on, bridges, boot order and the install ISO.

It does **not** contain the disk contents. A re-created VM has empty disks and boots the
install ISO, so you get a fresh Windows install on identical hardware — not the old
installation. PVE snapshots and the `usb0` passthrough of `winvm` are not recreated
(`usb0` is recorded under `dropped` in `vms.json` and reported at apply time).

## Requirements

- Python 3.14 (the repository pins it in `.python-version`), `uv`, and network access to
  the Proxmox API on port 8006.
- No third-party runtime dependencies: the client is `urllib` + `ssl`.
- On the target host: the storages, bridges and ISO files the definitions name. `apply`
  checks all of them before it writes anything.

## Credentials

Copy `.env.example` to `.env` and fill it in. `.env` is git-ignored — never commit it.

An API token is preferred (Datacenter → Permissions → API Tokens, privilege separation
off); a user and password also work, with `@pam` appended when no realm is given.

## Capture (read-only, safe to run any time)

    python3 capture.py --out vms.json

Useful options: `--vmids 101,103,104`, `--names winvm,winsrv`, `--keep-usb`,
`--node <node>`. Commit the resulting `vms.json` — a change to it is a change to the lab.

## Re-create

Always look first:

    python3 recreate.py plan --defs vms.json

Build them:

    python3 recreate.py apply --defs vms.json

That creates VMIDs 101/103/104 with empty disks. Add `--start` to boot each one straight
into its installer. Other options:

- `--only winvm,winsrv` — rebuild a subset
- `--vmid-map 101:901,103:903` — build under different VMIDs (how the acceptance run
  proves itself without touching the live VMs)
- `--force` — destroy an existing VM at that VMID first (asks for nothing; use with care)

Compare what is live against the file:

    python3 recreate.py verify --defs vms.json

Output is one line per VM; differences are listed by key and the exit code is 1 if any VM
drifted.

Remove VMs the file describes:

    python3 recreate.py destroy --defs vms.json --yes

## Kubernetes (observability lab)

`k8s.json` defines a 3-node k3s cluster on `delab` (Ubuntu 24.04 cloud-init VMs):
`k8s-cp` (10.30.23.241, server), `k8s-w1` (10.30.23.242) and `k8s-w2` (10.30.23.243),
each 2 vCPU / 8 GiB / 64 GiB on `zfs1`. VMID 110 is the shared cloud-init template.
A k3s **v1.37.4+k3s1** cluster with the bundled Traefik, ServiceLB and local-path storage.

Add a join token to `.env` (git-ignored) once:

    grep -q '^K3S_TOKEN=' .env || echo "K3S_TOKEN=$(openssl rand -hex 32)" >> .env

Build and verify the cluster:

    python3 provision.py plan      # image, template and node plan
    python3 provision.py prep      # add 'import' content to local, download the Ubuntu image
    python3 provision.py apply     # build template 110, clone and start 111-113
    python3 provision.py verify    # one line per VM; exit 1 on drift
    python3 bootstrap.py install   # install k3s over SSH, wait for all nodes Ready
    python3 bootstrap.py check     # 3/3 nodes Ready
    python3 bootstrap.py kubeconfig  # write ~/.kube/config (server https://10.30.23.241:6443)

`kubectl get nodes -o wide` then shows three Ready nodes. Logging in (kubeconfig, SSH,
kubectl recipes, Headlamp token) is documented in `docs/operations-k3s.md`. Weekly vzdump of 111-113 to
`local` (Sundays 03:00, keep 2) is created with `python3 provision.py backup`.

Tear the cluster down (destroys 111-113 then template 110):

    python3 provision.py destroy --yes

## Tear down and rebuild the lab stacks

`lab.py` is the one entry point for the two stacks this repository builds — `k3s`
(`k8s.json`) and `windows` (`vms.json`):

    python3 lab.py list              # stacks, definitions, what is live
    python3 lab.py status [stack]    # member VMs, state, drift
    python3 lab.py up <stack>        # build and start (refuses if members exist)
    python3 lab.py down <stack>      # stop and destroy the stack's VMs
    python3 lab.py rebuild <stack>   # down, then up
    python3 lab.py verify [stack]    # drift only; exit 1 on drift

Only one stack can be deployed at a time: `up` and `rebuild` refuse while the other
stack's VMs exist on the host (tear it down first with `down <other>`).
`down` and `rebuild` list exactly what they will destroy and make you type the stack name
(`--yes` skips the prompt; `--dry-run` prints the steps and changes nothing). `up k3s`
does the whole chain: image prep, template + 3 nodes, k3s install over SSH, kubeconfig and
the weekly backup job. `up windows` creates and starts 101/103/104 into the Windows
installer (empty disks). `down k3s` also removes the weekly backup job; `down` never
touches guests outside the stack.

## Headlamp UI (cluster GUI)

Headlamp is installed in the k3s cluster with Helm (chart `headlamp/headlamp` 0.47.0,
namespace `headlamp`, pod SA has no cluster permissions):

    helm repo add headlamp https://kubernetes-sigs.github.io/headlamp/
    helm install headlamp headlamp/headlamp --version 0.47.0 --namespace headlamp \
      --set service.type=LoadBalancer --set service.port=4466 \
      --set clusterRoleBinding.create=false

Open http://10.30.23.241:4466 and sign in with the `headlamp-admin` service-account token:

    kubectl -n headlamp get secret headlamp-admin-token -o jsonpath='{.data.token}' | base64 -d; echo

The token is cluster-admin; it lives in the `headlamp-admin-token` secret in namespace
`headlamp` (delete the secret to revoke it, or make a short-lived one with
`kubectl -n headlamp create token headlamp-admin --duration=24h`).

## Tests

    ./scripts/check.sh

52 tests, no network: the API is faked. The pre-commit hook runs the same gate
(`git config core.hooksPath scripts/hooks`).

## Caveats worth knowing

- **MAC addresses are re-used verbatim.** Never run a rebuilt VM alongside its original on
  the same bridge.
- **Volume names are cosmetic.** PVE may number a rebuilt disk `vm-301-disk-2` instead of
  `-disk-1`; verification compares sizes, not names.
- **`winvm`'s USB passthrough is dropped by design.** The original VM cannot be restarted
  while the device is absent from host bus 2 port 6.1 — plug it back in, or remove `usb0`
  from VM 103, before restarting it.
- **Nothing on the host backs these VMs up.** This tool rebuilds definitions, not data;
  a vzdump job is a separate concern.
