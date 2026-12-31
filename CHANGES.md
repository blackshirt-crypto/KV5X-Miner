# 1.0.5

- Mine solo or PPLNS. The miner asks when it starts, and uses the `"solo"` or `"pplns"` pool from `kv5x.config`.
- `--solo` and `--pplns`, or `"mode"` in the config, skip the question.
- Solo still checks that every job pays your own address.
- Configs from 1.0.4 still work, and mine solo as before.
- A job that arrives before the pool has sent the share difficulty is kept until it can start, instead of dropping the connection.
- The web page's BlkShirtPool look now has the Blackshirt Crypto logo and the colors of blkshirtpool.com.

# 1.0.4

First public release, numbered to match the Kvanta5 1.0.4 wallet.

- `bash start.sh` starts the miner and its web page together. Ctrl+C stops both.
- Works with solo ckpool, which sends the first job before the login reply.
- Refuses mainnet work on a chain that doesn't match block 232400.
- Sends at most one share a second when the network is easier than the pool, so the pool isn't flooded.
- Reports address, endpoint and config typos at startup, with the line number for typos.
- Shows 12 recent lines by default, "12 of 16 threads", and the blocks a pool or node accepted.
- Optional view-only web page with two looks and your own pictures.
- RandomX is included, so the download builds as it is.
