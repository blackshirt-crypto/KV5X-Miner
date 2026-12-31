# KV5X Miner

A CPU miner for **Kvanta5 (KV5)** on Linux, with a live web page to watch it from your browser.

KV5 has used its own version of the RandomX v2 algorithm since block 232300, so XMRig can't mine it. This miner can.

- ⛏ **Solo mining** through a pool, or straight to your own KV5 wallet or node
- 🤝 **PPLNS pool mining**, where miners share every block
- 💰 **0% developer fee**
- 🛡 **Safety checks:** it only mines on the official chain, and only jobs that pay your address unless you choose PPLNS
- 📊 **Web page** with hashrate, CPU temperature and network graphs
- 📱 **Watch from your phone** with Tailscale

![The web page, showing made-up sample numbers](docs/web-page.png)

## ⚡ Quick start

You need a 64-bit Intel or AMD CPU with AES support, about 3 GB of free memory, and one of these or newer: **Ubuntu 22.04, Linux Mint 21 or Debian 12**.

**1. Get a KV5 address.** In the [Kvanta5 wallet](https://github.com/Kvanta-Organization/Kvanta5-Core/releases), use your **P2QR Mining Address**. It starts with `3` or `kvqr1`.

**2. Download the miner.** Paste this into a terminal:

```bash
cd ~
wget https://github.com/blackshirt-crypto/KV5X-Miner/releases/download/v1.0.5/KV5X-Miner-1.0.5-Linux-x86_64.tar.gz
tar xzf KV5X-Miner-1.0.5-Linux-x86_64.tar.gz
cd KV5X-Miner-1.0.5
```

You can check that it runs on your computer with `./kv5x-cli --self-test`. It should end with `Self-test passed`.

**3. Add your settings.**

```bash
cp kv5x.config.example kv5x.config
nano kv5x.config
```

Put your own address in this line:

| Find | Change it to |
|---|---|
| `"address": "YourAddressHere",` | `"address": "YOUR_KV5_ADDRESS",` |

The two pools are already filled in. To use a different one, change its `endpoint`:

```
    "solo": {
        "endpoint": "blkshirtpool.com:3333",
        "password": "x"
    },

    "pplns": {
        "endpoint": "blkshirtpool.com:3343",
        "password": "x"
    },
```

Save with **Ctrl+O** then **Enter**, and close with **Ctrl+X**.

**4. Start mining.**

```bash
bash start.sh
```

The miner asks how you want to mine:

```
 How do you want to mine KV5?

   1) Solo    blkshirtpool.com:3333   Find a block and the whole reward is yours
   2) PPLNS   blkshirtpool.com:3343   Share every block, for smaller but steadier pay

 Type 1 or 2, then press Enter:
```

To skip the question, use `bash start.sh --solo` or `bash start.sh --pplns`. To stop it asking for good, set `"mode"` to `"solo"` or `"pplns"` in `kv5x.config`. Do that if the miner starts by itself, for example after a reboot.

Open **http://127.0.0.1:8055** in a browser on the same computer to see the web page. **Ctrl+C stops the miner and the page.**

**To mine again later:**

```bash
cd ~/KV5X-Miner-1.0.5
bash start.sh
```

## 🔨 Or build it yourself

Use this instead of step 2 if you'd rather compile it, or if the download doesn't run on your Linux version:

```bash
sudo apt update
sudo apt install git python3 build-essential cmake libssl-dev libboost-dev nlohmann-json3-dev
cd ~
git clone https://github.com/blackshirt-crypto/KV5X-Miner.git
cd KV5X-Miner
bash build.sh
```

At the end it should say `Self-test passed`. Then carry on from step 3, in this folder.

## 🎯 Pools

| Pool | Endpoint | Type | Pool fee |
|---|---|---|---|
| [Blackshirt Pool](https://blkshirtpool.com) | `blkshirtpool.com:3333` | Solo | 0% |
| [Blackshirt Pool](https://blkshirtpool.com) | `blkshirtpool.com:3343` | PPLNS | 1% |
| [Kvanta5.net](https://kvanta5.net) | `stratum.kvanta5.net:3999` | Solo | 0% |

Fees and ports can change, so check the pool's website.

**The pool has to support KV5 RandomX with KV5X Stratum.**

- **Solo:** whoever finds a block gets the whole reward, paid straight to their address. The miner checks that every job pays you.
- **PPLNS:** miners share each block by how much work they did. Blocks pay the pool first, then the pool pays you. The miner can't check your payout here, so only use a pool you trust.

The miner logs in as your address plus your `worker` name, for example `YOUR_KV5_ADDRESS.rig1`. Pool connections aren't encrypted, so leave the pool password as `x` and never use a real one.

## 📱 Watch your miner with Tailscale

[Tailscale](https://tailscale.com) connects your own devices privately, so you can check your miner from your phone or laptop anywhere. You don't open any ports on your router.

**1. On the mining computer,** install Tailscale and sign in:

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
```

**2. On your phone or laptop,** install the [Tailscale app](https://tailscale.com/download) and sign in to the same account.

**3. On the mining computer,** start the miner like this:

```bash
bash start.sh --tailscale
```

**4. Open the page.** Its address is near the bottom of the miner's screen, and looks like this:

```
 Web page: http://100.101.102.103:8055
```

Type that address into the browser on your phone or laptop, while Tailscale is connected. You can also find the number with `tailscale ip -4`.

The page is view-only and can't control the miner. It has no password and shows your payout address, so keep it on Tailscale or your home network. **Don't open port 8055 to the internet.**

**Mining on a computer you reach by SSH?** Start it inside `tmux`, so it keeps going when you disconnect:

```bash
sudo apt install tmux
tmux new -s kv5
bash start.sh --tailscale
```

Press **Ctrl+B**, then **D**, to leave it running. Come back with `tmux attach -t kv5`.

## 📊 The web page

![The BlkShirtPool look, showing made-up sample numbers](docs/web-page-blkshirtpool.png)

- **Try it without mining:** `python3 kv5_web.py --demo` shows made-up numbers.
- **Two looks:** the button at the top right switches between them.
- **Home network instead of Tailscale:** run `bash start.sh --bind 192.168.1.20`, with this computer's own address.
- **Your own pictures:** make a folder named `web-theme` in the miner's folder. Put a logo in it as `logo.png` and a background as `background.jpg`.
- **No page:** run `./kv5x-cli` instead of `bash start.sh`.

Network hashrate is an estimate from the difficulty. Graphs keep the last 24 hours.

## 🖥 The miner's screen

Example:

```
 KV5X 1.0.5 | RANDOMX V2 | SOLO / mainnet | Mining
 Worker: rig1 | Uptime: 00:07:12 | blkshirtpool.com:3333
 HASHRATE  9.74K H/s (10s)  |  Session avg 9.70K H/s  |  Hashes 4.19M
 CPU       16 of 24 threads  |  full dataset  |  NUMA single  |  affinity ON
 RESULTS   Accepted shares 194  |  Rejected 0  |  Blocks found 1  |  Pending 0
```

| On screen | Meaning |
|---|---|
| Accepted shares | The pool counted your work |
| Rejected | Should stay near 0 |
| Blocks found | Blocks the pool or your node accepted. One can still lose to another block found at the same moment, so check your wallet. |
| 16 of 24 threads | How many of this computer's CPU threads are mining |

**Measured speed**

| CPU | Threads | Hashrate |
|---|---|---|
| AMD Ryzen 9 3900X | 16 of 24 | 9.74 KH/s |

## 🏠 Mine to your own wallet or node

No pool needed. Use Kvanta5 **1.0.4 or newer**, fully synced.

**1.** Add these lines to the top of the wallet's `kvanta5.conf`, with your own password, then restart the wallet:

```
server=1
rpcuser=kv5miner
rpcpassword=CHOOSE_A_LONG_PASSWORD
```

**2.** In `kv5x.config`, change `"mode": "ask"` to `"mode": "rpc"`. Set your `"address"`, and put the same password inside `"rpc"`.

**3.** Run `bash start.sh`.

**Wallet on a different computer?** You can connect them with Tailscale. In this example the wallet computer is `100.101.102.104` and the miner is `100.101.102.103`. Use your own numbers from `tailscale ip -4`.

Add these to `kvanta5.conf` on the wallet computer, then restart the wallet:

```
rpcbind=127.0.0.1
rpcbind=100.101.102.104
rpcallowip=127.0.0.1
rpcallowip=100.101.102.103
```

Then in `kv5x.config` on the mining computer, set the endpoint inside `"rpc"`:

```
        "endpoint": "100.101.102.104:55550",
```

**Never open port 55550 to the internet.** `kv5x.config` now holds a password, so keep it private: `chmod 600 kv5x.config`.

## 🔧 Settings

These are in `kv5x.config`. Restart the miner after a change.

| Setting | What it does |
|---|---|
| `mode` | `ask` (choose at the start), `solo`, `pplns`, `rpc` (own node) or `benchmark` |
| `solo`, `pplns` | The pool to use for each choice |
| `worker` | A name for this computer, letters and numbers |
| `threads` | `"auto"`, or a number such as `8` |
| `light_mode` | `true` uses far less memory but is much slower |
| `recent_events` | How many recent lines to show, up to 40 |
| `stats_file` | Where the miner saves live numbers for the web page. `""` turns it off when you run `./kv5x-cli` by itself. It never holds a password. |
| `huge_pages` | Faster if the system has huge pages set aside (see below) |

**Fewer threads** keep the computer cooler and easier to use. Set `"threads"` to a number to choose.

**Huge pages** can raise the hashrate. This sets them up until the next reboot, and uses about 2.5 GB of memory:

```bash
sudo sysctl -w vm.nr_hugepages=1280
```

## 🛠 Troubleshooting

| Message | What to do |
|---|---|
| `Pool is on the wrong chain` / `Node is on the wrong chain` | Don't mine there. The pool or node has to get back on the official chain first. |
| `Node has not reached block 232400` | Let the node finish syncing. If it's stuck, it may be on the wrong chain. |
| `WARNING: network difficulty is below the pool's share difficulty` | Tell the pool's owner. Its node may be on the wrong chain. |
| `not KV5X Stratum` | That pool or port isn't for KV5 RandomX. |
| `pool job does not pay your requested address` | You chose solo, but this is a PPLNS pool. Start again and choose PPLNS, or check the `solo` endpoint. |
| `RPC authentication rejected` | The username or password doesn't match `kvanta5.conf`. |
| `Chain check skipped` | Mining still works. Add `getblockhash` to the RPC user's `rpcwhitelist` to turn the check on. |
| `GLIBC_... not found` or `libcrypto.so.3` missing | Your Linux version is too old for the download. Build it yourself instead. |
| `Not enough free memory` | Close other programs or use `light_mode`. |

Block 232400 on the official chain is `62b349cafd675d40330cc65526f216233bae15e40c2c3b0508d41fd14abe4b52`.

## 🆘 Help

Ask in the [Kvanta5 Discord](https://discord.gg/qmVwkcU5ju). Don't post your `kv5x.config` there, because it can hold a password.

- Kvanta5 website: https://kvanta5.org
- Kvanta5 wallet and node: https://github.com/Kvanta-Organization/Kvanta5-Core

## 🤝 Credits

Made by the **KV5 Dev Team**.

It includes [RandomX](https://github.com/tevador/RandomX) v2.0.1 by tevador and The Monero Project, with only `RANDOMX_ARGON_SALT` changed. The web page's lettering is a renamed copy of letters from the Pirata One font.

## 📝 License

MIT, see [LICENSE](LICENSE). RandomX has its own license in [randomx-kv5-v2/LICENSE](randomx-kv5-v2/LICENSE), and the lettering's is in [FONT-LICENSE.txt](FONT-LICENSE.txt).

## ⚠ Disclaimer

Mining uses a lot of electricity and makes your computer run hot, so watch your temperatures. Solo mining pays only when you find a block. In PPLNS, the pool handles your payouts. This software comes with no warranty.
