# xron

A lean, single-purpose **XNM (XENBLOCKS)** GPU miner you can run on any CUDA
cloud — **vast.ai, RunPod, Lambda,** or your own box — mining to **your own
`0x` address**.

Non-custodial: the only account value is your **public** `0x` mining address.
**No private keys, ever.** No aggregator, no fleet ops, no telemetry.

> Build a launch command from your address with the web helper:
> **[XRON Miner — Docker Launcher Builder](https://claude.ai/artifact/Caj2rbYEFTipS5QdncE3Gb)**

---

## Run it — pick the lowest-friction path

### A. One-line bootstrap — no Docker, no registry *(least friction)*

Paste this as your vast.ai **On-start script** (or run it on any SSH GPU box),
and set `WALLET_ADDR` in the environment:

```bash
curl -fsSL https://raw.githubusercontent.com/BruhhBruhh/xron/main/bootstrap.sh \
  | WALLET_ADDR=0xYourAddress bash
```

Use any stock image, e.g. `nvidia/cuda:12.2.2-devel-ubuntu22.04`. The script
installs deps, pulls this repo, builds the CUDA kernel **for the exact card you
rented**, and mines. Nothing to push anywhere.

### B. Public Docker image — zero-auth `docker run`

Once GitHub Actions has built the image (it runs on every push to `main`) and
you've flipped the package to **Public**, run it anywhere with no login:

```bash
docker run --gpus all -e WALLET_ADDR=0xYourAddress \
  -v xron-cache:/opt/xron/cache \
  ghcr.io/bruhhbruhh/xron:latest
```

On **vast.ai / RunPod**: set the image to `ghcr.io/bruhhbruhh/xron:latest`,
launch mode **Entrypoint**, env `WALLET_ADDR=0x...`. See
[`docker/README.md`](docker/README.md) for per-cloud steps.

> First boot downloads the ~5–6 GB image, so a **low-bandwidth host boots
> slower** (a one-time cost per instance). Pick a higher **Inet Down** if you
> want a faster start.

### C. Build locally

```bash
bash docker/build.sh                 # -> xron:latest
docker run --gpus all -e WALLET_ADDR=0xYourAddress xron
```

---

## Configuration

| Var | Default | Meaning |
|-----|---------|---------|
| `WALLET_ADDR` | — **(required)** | Your `0x…` address; it gets credited. |
| `DRY_RUN` | `0` | `1` = hash but **do not** submit (safe test). |
| `MINE_SECONDS` | `0` | Run time; `0` = until stopped. |
| `MODE` | `gpu` | `gpu` (xron_hash) or `scan` (C-side keygen, usually faster). |
| `BATCH` | `384` | GPU batch size. |
| `DEPTH` | `3` | GPU pipeline depth. |
| `XRON_DIFFICULTY_POLL` | `10` | Seconds between live difficulty checks. |

Multi-GPU is automatic — one miner per visible GPU, streamed to the log as `[gpu N] …`.

**First start compiles the kernel** (a few minutes) and caches it in
`/opt/xron/cache`; mount a volume there to skip the rebuild on restart.

**Rigs follow live difficulty.** When it moves, the GPU worker restarts at the
new value (a few seconds), with a smaller batch if the card needs the memory.

**Finds are saved before they are sent.** Each block is written to
`/opt/xron/cache/outbox` first, then submitted in the background and retried
until the server answers, so an outage or a restart doesn't lose it. Two limits:

- If the instance is destroyed and the cache isn't on a persistent volume, any
  unsent finds go with it.
- A block mined below the current difficulty waits until difficulty drops back,
  and a missed XUNI waits for the next `:55-:05` window.

**Blocks can't be claimed from the pulse feed.** In rigid mode, a block's proof is
published only after the server accepts the block, so its key stays on the rig
until then. With `DRY_RUN=1` nothing is submitted and proofs publish right away,
which means someone else could claim the XNM for those blocks.

See or send what's waiting from `/opt/xron/core` (`/opt/xron/src/core` with the
bootstrap): `python3 -m xron_core.outbox` or `python3 -m xron_core.outbox --send`.

Hashrate is **difficulty-dependent** (live `/difficulty` is the Argon2
`memory_cost`), so compare numbers only at the same difficulty.

## Publishing this repo (one-time)

```bash
# from this folder, after you create an EMPTY public repo on github.com:
git init -b main
git add -A && git commit -m "xron: XNM GPU miner + vast.ai docker/bootstrap"
git remote add origin https://github.com/BruhhBruhh/xron.git
git push -u origin main
```

GitHub Actions then builds and pushes `ghcr.io/bruhhbruhh/xron`. Make that
package **Public** once (Packages → xron → settings) for zero-auth pulls.

## Layout

```
core/xron_core/   MIT protocol + miner loop (CPU reference + GPU driver)
core/gpu/         GPL-2.0 CUDA build (argon2-gpu glue: xron_hash / xron_mine)
docker/           Dockerfile, entrypoint, compose, per-cloud README
bootstrap.sh      no-Docker one-line installer (path A above)
```

## License

- `core/xron_core/` — **MIT** ([`core/LICENSE`](core/LICENSE)).
- `core/gpu/` links argon2-gpu and is therefore **GPL-2.0-or-later**
  ([`core/gpu/COPYING`](core/gpu/COPYING)); the Docker image, which includes it,
  is distributed under GPL-2.0-or-later.
