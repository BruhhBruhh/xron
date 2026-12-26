# xron — one-container XNM GPU miner

A lean, single-purpose Docker image that mines **XNM (XENBLOCKS)** to **your own
0x address** on any CUDA GPU cloud — vast.ai, RunPod, Lambda, or your own box.

It is the miner and nothing else: no aggregator, no fleet ops, no MCP, no Pro
service. Non-custodial — the only account value is your **public** 0x address.
No private keys, ever.

> The free miner (`gpu/`, which links argon2-gpu) is **GPL-2.0-or-later**; the
> `xron_core` protocol is MIT. See `../core/LICENSE` and `../core/gpu/COPYING`.

---

## TL;DR

```bash
# build (from the repo root, where core/ lives)
bash docker/build.sh                      # -> xron:latest

# run — mine to YOUR address, live
docker run --gpus all -e WALLET_ADDR=0xYourAddress xron
```

On first start it compiles the argon2-gpu CUDA kernel **for the exact card you
are on** (a few minutes), caches it, then mines. Mount a volume at
`/opt/xron/cache` to keep that build across restarts.

---

## What you need

- A **0x mining address** (any EVM address — this is what gets credited; XNM now
  settles to its mapped X1 / SVM address). This is your "EIP address".
- A machine (or rented instance) with an **NVIDIA GPU** and recent drivers.
- Docker with the **NVIDIA Container Toolkit** (so `--gpus all` works). Every
  managed GPU cloud below already has this.

## Configuration (environment variables)

| Var | Default | Meaning |
|-----|---------|---------|
| `WALLET_ADDR` | — **(required)** | Your `0x…` address; it gets credited. |
| `DRY_RUN` | `0` | `1` = hash but **do not** submit (safe test). |
| `MINE_SECONDS` | `0` | Run time; `0` = until the container stops. |
| `MODE` | `gpu` | `gpu` (xron_hash) or `scan` (C-side keygen, usually faster). |
| `BATCH` | `384` | GPU batch size. Raise on big-VRAM cards. |
| `DEPTH` | `3` | GPU pipeline depth. |

Multi-GPU is automatic: one miner is pinned per visible GPU, each streamed to the
container log as `[gpu N] …`.

---

## vast.ai

Two zero-login options — both avoid a Docker registry account.

### Easiest: on-start bootstrap (no image)

1. **Rent** any GPU on a stock CUDA image, e.g. `nvidia/cuda:12.2.2-devel-ubuntu22.04`.
2. Set the instance **On-start script** to:
   ```bash
   curl -fsSL https://raw.githubusercontent.com/BruhhBruhh/xron/main/bootstrap.sh \
     | WALLET_ADDR=0xYourAddress bash
   ```
3. Watch the instance **On-start log** — the kernel builds, then `[gpu 0] …`
   hashrate and `>> SUBMIT status=200` on accepted blocks.
4. **Stop/Destroy** to stop billing.

### Prebuilt GHCR image

Once GitHub Actions has published `ghcr.io/bruhhbruhh/xron` (public):

1. **cloud.vast.ai → Templates → New** — **Image:** `ghcr.io/bruhhbruhh/xron:latest`,
   **Launch mode:** *Entrypoint*, **Environment:** `WALLET_ADDR=0xYourAddress`,
   **Disk:** ~20 GB.
2. **Search → Rent**, read the **Logs**, **Stop/Destroy** when done.

> **Boot time depends on the host's bandwidth.** The image is ~5–6 GB (CUDA
> *devel* base), so the host downloads it once before the miner starts. On a
> low-bandwidth host (low **Inet Down**) the first boot can take several
> minutes; a fast host (≥1 Gbps) pulls it in under a minute. It's a one-time
> cost per instance — pick whatever bandwidth you're comfortable with, and
> mount a volume at `/opt/xron/cache` if you want restarts to skip the kernel
> rebuild too.

---

## RunPod

1. Push the image (as above).
2. **Pods → Deploy → Custom / community GPU.**
3. **Container Image:** `ghcr.io/bruhhbruhh/xron:latest`.
4. Leave the **Container Start Command empty** (the image's entrypoint runs the
   miner). Add env var `WALLET_ADDR=0xYourAddress`.
5. Add ~20 GB container/volume disk; mount a persistent volume at
   `/opt/xron/cache` to keep the compiled kernel between restarts.
6. Deploy and read the pod **Logs**.

## Lambda Cloud / Paperspace / bare metal

These give you an SSH box with the NVIDIA toolkit. Install Docker if needed, then:

```bash
docker run --gpus all \
  -e WALLET_ADDR=0xYourAddress \
  -v xron-cache:/opt/xron/cache \
  ghcr.io/bruhhbruhh/xron:latest
```

Or build locally and use **docker compose**:

```bash
WALLET_ADDR=0xYourAddress docker compose -f docker/docker-compose.yml up --build -d
docker compose -f docker/docker-compose.yml logs -f
```

---

## Verifying it works

- **Dry run first** (no submissions): add `-e DRY_RUN=1`. You should see a banner,
  a live hashrate, and `XEN11 / super / XUNI` finds — but no `SUBMIT` lines.
- **Live**: with `DRY_RUN=0` (default), accepted blocks print
  `>> SUBMIT status=200 …`; credit lands against your address's mapped X1 account.
- Hashrate is **difficulty-dependent** (the live `/difficulty` is the Argon2
  `memory_cost`), so compare numbers only at the same difficulty.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `nvidia-smi not found` / `no GPUs detected` | Run with `--gpus all`; on a cloud, pick a GPU instance and the NVIDIA runtime. |
| Build fails at `build_rig` | The card's compute arch couldn't be detected/compiled; check the build log. Needs internet to clone argon2-gpu on first start. |
| Rebuilds every restart | Mount a volume at `/opt/xron/cache`. |
| Want more speed | Try `MODE=scan`, raise `BATCH` on high-VRAM cards. |
