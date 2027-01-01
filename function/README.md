# function/ — the function cluster on the Ubuntu dev machine

A second, separate Kubernetes cluster on the dev machine, for the OVC Function service: Kata Containers with Firecracker
(`kata-fc`), Knative Serving and net-kourier, a code registry, a log store with Vector, and the function worker
([OpenViCloud/titan-function-worker](https://github.com/OpenViCloud/titan-function-worker)). The dev control plane knows it
as function cluster `local-function` (`FunctionClusters__0__Id` in `gitops/control-plane/kustomization.yaml`). It is not part of the dev cluster `local`
(`titan-k3s`, `titan-incus`); ArgoCD does not read this directory (it is outside `gitops/` and `base/`), and macOS has no
such cluster: Kata's `fc` shim needs KVM and exists for x86_64 only. Design: [docs/topology.md](../docs/topology.md#function-cluster).

It runs **on the host**, not in a Lima VM: a VM would nest KVM, and the cold start numbers would not be a real machine's.

| | |
|---|---|
| k3s API / kubelet | `:6444` / `:10350` on **every interface** of the host, not only loopback (k3s's default, and this host has no firewall on: `ufw` `ENABLED=no`); nearly every path needs credentials (`/cacerts` of the API answers without). Lima holds `6443`, `10250` on `127.0.0.1`; flannel `host-gw` (Lima holds UDP `8472`). k3s also listens on loopback ports of its own (`6445`, `10010`, `10248`…), none of them Lima's |
| Registry | `127.0.0.1:5100` (loopback; `titan-k3s`'s pods reach it at `host.lima.internal:5100`, where the dev control plane pushes function images), images as `localhost:5100/<repo>@sha256:…`. It frees the room of deleted images at each start, before it serves, and at 19:00 UTC every day, when it stops serving for it (`manifests/cluster/registry-run.sh`) |
| Log store | VictoriaLogs v1.54.0 on `127.0.0.1:9428` (loopback; `titan-k3s`'s pods reach it at `host.lima.internal:9428`, where the dev control plane reads a function's log), seven days, Basic Auth on every endpoint: user `titan`, the password `FUNCTION_LOGS_PASSWORD` of `secrets.env` (made by `lima/scripts/bootstrap-secrets.sh`), which `up.sh` writes into Secret `victorialogs-auth` and the worker's Secret through stdin. Vector 0.61.0 on every node ships what the function's own container of a tenant's pod prints (namespaces `t-*`; `user-container`, `function`) with the tenant, function and version from the pod's labels; the function worker writes the line of a cron run stopped at its timeout. Data in `/var/lib/fn-cluster/victorialogs` and `/var/lib/fn-cluster/vector` |
| Function URL | `http://fn<26>.fn.localhost` through Kourier's `ClusterIP`, from the host only (the connector of `up.sh --public`, next row, hands Kourier requests for the public domain, which dev does not set). The name carries no namespace (`domain-template`), so a Knative Service name is one host for the whole cluster: Titan's are `fn<26>`; the samples of `verify.sh` and `runtimes-verify.sh` (`hello`, `fn-<language>`) cannot meet them |
| Public way in | Off by default: a run without the flag applies neither the connector nor its Secret. `printf 'TUNNEL_TOKEN=%s\n' "$token" \| bash function/up.sh --public` also applies `manifests/public`: two `cloudflared` pods in namespace `titan-function-public`, a Cloudflare Tunnel connector that hands every request to Kourier (`http://kourier.kourier-system.svc.cluster.local`; the tunnel's hostnames and that target are its remote configuration at Cloudflare, titan-ops `features/ovc-function/design.md#function-url`), and a NetworkPolicy that lets them reach only Kourier's gateway pod on `8080`, the cluster DNS and port `7844` of the IPv4 addresses that are not private, and lets nothing reach them. The token comes on stdin, never argv or a file, into Secret `cloudflared-tunnel-token`; a terminal on stdin is refused. Dev has no domain and no tunnel, so nothing here runs on it between measures |
| Kubeconfig | `/etc/rancher/k3s/k3s.yaml`, a cluster-admin credential readable by every user of the host (mode 0644); the k3s installer also links `/usr/local/bin/kubectl` to `k3s`, so a bare `kubectl` with no `KUBECONFIG` talks to this cluster. Never apply with the dev cluster's kubeconfig (`~/.lima/titan-k3s/copied-from-guest/kubeconfig.yaml`) or a default `kubectl` context |
| Data | `/var/lib/fn-cluster` (thin pool 30 GiB + 2 GiB metadata on two sparse files, registry data, the log store's and Vector's data) |
| Function worker | Namespace `titan-function-system`, one pod on the host's network: it reaches the dev control plane at `http://api.localhost:8080` (Lima forwards `titan-k3s`'s ingress to the host's `127.0.0.1:8080` only, [docs/network.md](../docs/network.md); `hostAliases` pins the name), `/healthz` on `:10390` of every interface. Its token is the control plane's internal token, `INTERNAL_TOKEN` of `secrets.env`; `up.sh` writes it into Secret `function-worker-secrets` through stdin; the worker reads it at start, so a rotated token needs `kubectl --kubeconfig /etc/rancher/k3s/k3s.yaml -n titan-function-system rollout restart deploy/function-worker`. Image pinned by digest in `manifests/worker/deployment.yaml` (no `pull-images.py`: change the digest by a PR) |
| RAM | about 2 GiB with Knative idle, plus the log store and Vector (RSS 8.6 MiB and 48.5 MiB idle, before any function printed, 2026-11-29). Lima's two VMs hold 9 of the host's 15 GiB, so `host-memory.sh` must say `OK` (`install.sh` and `up.sh` run it) |

## Run it

```bash
sudo bash function/host/install.sh      # once: thin pool, k3s (--secrets-encryption), kata-deploy (shim fc, devmapper)
bash function/up.sh                     # Knative 1.24.0, net-kourier, RuntimeClass kata-fc, registry, log store and Vector, function worker; the local cluster first (secrets.env)
printf 'TUNNEL_TOKEN=%s\n' "$token" | bash function/up.sh --public   # also the Cloudflare Tunnel connector (off by default; token on stdin)
bash function/verify.sh                 # a sample function through the registry and Knative, the log store's Basic Auth (secrets.env), and a function pod's line reaching the log store; PASS/FAIL per line
bash function/runtimes-verify.sh <sha>  # the runtime images of OpenViCloud/titan-function-runtimes (python3.15, nodejs26, go) at the full 40-hex commit <sha>, run as Knative Services and CronJobs
```

The last step of `install.sh` runs `systemctl disable k3s`, so k3s does not start at boot (the RAM belongs to the Lima VMs
first); `systemctl is-enabled k3s` says which it is. `sudo systemctl start k3s` brings the cluster back, and the thin pool with
it. `sudo systemctl stop k3s` ends the k3s server only (from the unit's `KillMode=process`: its containers keep running; `stop` itself was not run); `sudo k3s-killall.sh` is k3s's script to end the containers (whether it ends Kata pods, and what RAM it frees, are not measured). Remove everything the install put on the host:

```bash
sudo bash function/host/uninstall.sh
```

## What is where

- `host/install.sh`, `host/uninstall.sh`: the parts that need root. `host/node-images.sh`: makes the kubelet list every image of the machine in `node.status.images` (it lists the 50 largest otherwise, and the function worker reads that list to know which runtime a machine has); `install.sh` runs it, and `sudo bash function/host/node-images.sh` does it on a host that is already installed (it restarts k3s if it runs (active, activating or reloading), waits until the kubelet reports the setting, and puts the old file back (or removes the new one) if it does not; on the dev host the containers kept running and the worker pod did not restart).
- `manifests/worker`: the function worker (namespace; RBAC: list nodes, list the pods of every namespace (the count of instances alive and the time each cron run ran, for billing), get/create/patch pods and delete them as a collection in `titan-function-system`, and cluster-wide the objects of a tenant's namespace (create, patch) and every kind a function is made of (get, list, create, patch, delete, also as a collection: Secrets, Knative Services and revisions, CronJobs and Jobs, a custom hostname's domain claim and domain mapping); Deployment with the cluster's ranges for a tenant's `NetworkPolicy` and the log store's address).
- `manifests/public`: the Cloudflare Tunnel connector and its NetworkPolicy (namespace `titan-function-public`; applied by `up.sh --public` only).
- `manifests/logs`: VictoriaLogs and Vector (namespace `titan-function-logs`; Vector's RBAC: get, list, watch pods, namespaces and nodes, nothing written).
- `manifests/crds`, `manifests/cluster`: kustomize. Knative and net-kourier are not copied here: the kustomizations download
  their release assets (tag-pinned) and `manifests/pins.txt` holds each file's SHA-256. `tests/test_function_cluster.py` (CI)
  checks it; `up.sh` does not, so a tag moved after the fact changes what `up.sh` applies and only CI turns red. net-kourier names `envoy:v1.37-latest`; the kustomization replaces it with a digest.
- `sample/`: a function (`hello/`), one sample function per runtime image of `titan-function-runtimes` (`runtimes/python`, `runtimes/node`, `runtimes/go`: `runtimes-verify.sh` zips and composes them) and the two stdlib-only scripts that turn a function into an image: `copy_image.py` puts a runtime
  image (amd64) into the registry (anonymous pull from Docker Hub, which rate-limits, or from `ghcr.io`, where the runtime packages are public), `compose_image.py` turns a zip into an image whose layers are the runtime's, mounted from
  its repository (HTTP 201, nothing copied), plus one layer with the zip's files under `/function`.
- `tests/test_function_cluster.py` (CI): render, pins, ports, and the gates of the scripts.

Network it uses: `get.k3s.io` and `github.com` (k3s installer and binary, Knative and net-kourier release assets), `ghcr.io` (kata-deploy chart, job image), `quay.io` (kata-deploy and kubectl images; the kubectl one is `latest`), `gcr.io` (Knative images), `docker.io` (k3s's mirrored system images, Envoy, `registry:2`, and `verify.sh`'s anonymous pull of `python:3.12-slim`), and for `runtimes-verify.sh` `ghcr.io` (the runtime images) and `github.com` (the Go sample is built against the public library at the given commit). Nothing is signed in.
