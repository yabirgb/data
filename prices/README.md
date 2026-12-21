# Historical USD prices

The manifest records the finalized Ethereum mainnet block, Chainlink feed proxies,
year boundaries (UTC, end exclusive), row counts and SHA-256 of each gzip file.
The CSV columns are Unix seconds and decimal USD per unit of ETH, BTC or SOL.

## Rebuild

Use Python 3.13 or 3.14. Set `ETHEREUM_RPC_URL` privately to an archive RPC endpoint
with historical `eth_call` support. Keep the URL and cache outside the repository.

```sh
uv run --no-project --with-requirements requirements.txt python scripts/generate_chainlink_prices.py
```

By default the generator uses the finalized head. Pass `--block` with the block
number from the manifest to reproduce a snapshot. Use `--output` to build in a
separate directory and `--cache` to override `~/.cache/rotki-chainlink`.
Use a fresh cache to verify from scratch. Compression can differ across zlib versions.

## Methodology

See [How the hourly prices are calculated](METHODOLOGY.md) for feed selection,
upgrade boundaries, freshness rules, missing hours and verification.
