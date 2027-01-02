<!-- SPDX-License-Identifier: GPL-2.0-or-later -->
# Mine on Vast without Docker — plain-English walkthrough

This gets a rented GPU mining to your address. No experience needed. You'll rent
a computer on Vast, open a **terminal** on it (just a text box where you type
commands — you'll mostly copy-paste), and paste in a couple of blocks.

**What you need first:**
- A Vast account with some credit on it (renting a GPU costs money by the hour).
- Your **0x mining address** (the one that gets XENBLOCKS credit).
- Your **X1 payout address** (where SOLPOW is minted).

Both of those are *public* addresses. You never type any private key or seed
phrase onto the rented machine — nothing here can touch your funds.

---

## Step 1 — Rent a GPU on Vast

1. Go to **console.vast.ai** and sign in.
2. Find a GPU offer you like (an RTX 4090 / 5060 Ti / A4000 etc. all work).
3. Before you click rent, set two things in the instance's config:
   - **Image / template:** use
     `nvidia/cuda:12.8.1-devel-ubuntu22.04`
     (the 12.8 one matters for newer 50-series cards).
   - **Ports / Docker options:** add `-p 8737:8737`
     (this is the one port the SOLPOW side needs. If you can't find the field,
     that's OK — you'll still mine XENBLOCKS; just tell me and I'll sort the port
     out with you.)
4. Click **Rent**. Wait for it to show up under the **Instances** tab with a
   status of *running* (a minute or two).

---

## Step 2 — Open a terminal on the rented machine

On the **Instances** tab, your rented box has buttons. You want a terminal to it:

- Look for a **terminal / shell button** (often a `>_` icon) and click it — a
  black text window opens in your browser. **That's the terminal.**
- If your box shows a **Jupyter / "Open"** button instead, click it; in the page
  that opens, click **New ▸ Terminal**. Same thing.

A terminal is just a box where you paste a command and press **Enter** to run it.
That's all you'll do. If neither button appears, stop here and tell me — I'll walk
you through the one other way (SSH) live.

---

## Step 3 — Install + download (paste this, press Enter)

Click into the terminal, paste the whole block below exactly as-is, and press
Enter. It sets things up and downloads the miner. It takes a few minutes and
prints a lot of text — that's normal. Wait until it stops and you get your
blinking prompt back.

```bash
export DEBIAN_FRONTEND=noninteractive; apt-get update -y && apt-get install -y --no-install-recommends git cmake build-essential curl ca-certificates python3 python3-pip ocl-icd-opencl-dev opencl-headers tmux && pip3 install --no-cache-dir argon2-cffi passlib cryptography && git clone https://github.com/BruhhBruhh/xron.git ~/xron && echo "===== SETUP DONE — go to Step 4 ====="
```

When you see `===== SETUP DONE =====`, move on.

---

## Step 4 — Put in your addresses, then start mining

1. Copy the block below into a notes app first.
2. Replace the two things in quotes:
   - `0xYOUR_0x_ADDRESS` → your real 0x mining address
   - `YOUR_X1_PAYOUT_ADDRESS` → your real X1 payout address
   - **Keep the quotation marks.** Change nothing else.
3. Paste the edited block into the terminal and press Enter.

```bash
export WALLET_ADDR="0xYOUR_0x_ADDRESS"
export XRON_PAYOUT="YOUR_X1_PAYOUT_ADDRESS"
export XRON_CORE="$HOME/xron/core"
export XRON_CACHE="$HOME/.xron-cache"
export XRON_RIGID=1
export PULSE_PORT=8737
cd ~/xron
tmux new -s mine 'bash docker/entrypoint.sh; echo; echo "[miner stopped — read any error above]"; bash'
```

The screen switches into the live miner. The **first** start spends a few minutes
compiling for your exact card ("compiling the argon2-gpu kernel…") — let it. Then
you'll see hashrate lines. That means it's working.

---

## Step 5 — Leave it running

The miner only runs while the box is rented. You do **not** need to keep the
browser terminal open:

- **To leave it running and close the tab:** press **Ctrl+b**, let go, then press
  **d**. (That "detaches" — the miner keeps going in the background.) Now you can
  close the browser.
- **To come back and watch it later:** open the terminal again (Step 2) and paste:
  ```bash
  tmux attach -t mine
  ```
- **To stop mining for good:** the cleanest way is to **destroy the instance** on
  Vast's Instances tab (that's also what stops it charging you).

---

## Step 6 — Check it's actually earning

- **XENBLOCKS (XNM):** within a few minutes your **0x address** should start
  showing blocks on the XENBLOCKS leaderboard. It submits automatically.
- **SOLPOW:** your trusted attester box picks the rig up on its own and mints
  SOLPOW to your X1 payout — nothing else to do on the rig. (If you mapped 8737
  in Step 1, it'll find it; if not, ping me.)

---

## If anything looks wrong

- It says `set WALLET_ADDR=…` and exits → you didn't replace the address in Step 4
  (or dropped a quote). Redo Step 4.
- `nvidia-smi not found` / `no GPUs` → the instance isn't a GPU box or didn't boot
  right; destroy it and rent another.
- Build errors during "compiling the kernel" → usually a too-old image; make sure
  you used the `12.8.1-devel` image from Step 1.

Send me a screenshot of the terminal and I'll tell you exactly what's up.

---
---

## Appendix — for the curious (optional, skip this)

The `bash docker/entrypoint.sh` in Step 4 is doing all the work. If you ever want
to run the pieces by hand instead:

```bash
cd ~/xron
# build the CUDA kernel for this card:
bash core/gpu/build_rig.sh ~/xron-gpu
bash core/gpu/compile_glue.sh ~/xron-gpu/argon2-gpu core/gpu
# run one miner process on GPU 0:
cd core
CUDA_VISIBLE_DEVICES=0 python3 -m xron_core \
  --account "$WALLET_ADDR" \
  --gpu --xron-hash ~/xron-gpu/argon2-gpu/xron_hash \
  --batch 384 --depth 3 --worker 0 --seconds 0 \
  --execute --rigid
```

Notes: only `XRON_CACHE` needs to survive a restart (it holds the compiled kernel
+ the rig's identity). `DRY_RUN` defaults to 0, so it submits XENBLOCKS **and**
mints SOLPOW from the same work; set `DRY_RUN=1` only if you want SOLPOW-only. The
rig only ever holds your public addresses and serves a read-only feed on 8737 —
the attester (which spends XNT and holds the admin key) always runs on your
trusted box, never here.
