# How the hourly prices are calculated

Each row gives the USD price of one unit of the asset at a UTC hour boundary.
The source is a Chainlink oracle answer. The series contains no exchange trades,
volume, candles or fiat conversions.

## Sources and snapshot

All three proxies run on Ethereum mainnet. BTC and SOL are direct USD feeds,
so their prices do not depend on a wrapped token or a stablecoin peg.

| Feed | Ethereum proxy | First included phase |
| --- | --- | --- |
| ETH/USD | [0x5f4eC3Df9cbd43714FE2740f5E3616155c5b8419](https://etherscan.io/address/0x5f4eC3Df9cbd43714FE2740f5E3616155c5b8419) | 2 |
| BTC/USD | [0xF4030086522a5bEEa4988F8cA5B36dbC97BeE88c](https://etherscan.io/address/0xF4030086522a5bEEa4988F8cA5B36dbC97BeE88c) | 2 |
| SOL/USD | [0x4ffC43a60e009B551865A93d232E33Fce9f01507](https://etherscan.io/address/0x4ffC43a60e009B551865A93d232E33Fce9f01507) | 1 |

The [generator](../scripts/generate_chainlink_prices.py) pins one finalized
Ethereum block for all assets. The [manifest](index_v1.json) records its number,
hash and timestamp. No hourly boundary after this timestamp is included.

## Reconstructing the history

1. Read the proxy's decimals and require eight. Use the high 16 bits of each
   [Chainlink round ID](https://docs.chain.link/data-feeds/historical-data)
   to identify the aggregator phase. The low 64 bits identify the round.
2. Start at round one of the first readable phase. ETH and BTC phase 1 lack
   readable `getRoundData` history. Earlier observations from the first readable
   aggregator can predate the proxy itself.
3. At each subsequent upgrade, read the outgoing proxy's last round at the
   block before activation and the incoming round at the activation block.
   Ignore later updates by the retired aggregator and earlier test rounds of
   the replacement. The incoming answer becomes available no earlier than
   activation, even if it was calculated before that block.
4. Batch `getRoundData` calls through Multicall at the last block of each
   phase, using the snapshot block for the active phase. The generator lists
   individually verified phase 2 calls that revert in `UNAVAILABLE`. Unexpected
   RPC failures or a change to the expected phase stop the build.
5. Keep positive answers with a positive `updatedAt` and an `answeredInRound`
   equal to the requested round. Divide the integer answer by 100,000,000
   using decimal arithmetic.

## Sampling and gaps

For each boundary H, select the last eligible answer available by H whose
original update time is in the interval (H − 3,600 seconds, H]. An update
exactly at H belongs to H. When no answer qualifies, omit the row. There is
no interpolation or carry-forward across empty hours. SOL updates less
frequently, so consumers should expect more missing hours.

For example, the SOL proxy switched at [block 20,464,443](https://etherscan.io/block/20464443)
on 2024-08-05 at 19:25:59 UTC. The incoming answer of 127.409 USD was already
available on the new aggregator. It became eligible at the switch and was
still fresh at 20:00 UTC. An update from the retired aggregator at 19:49:35
UTC is excluded.

Rotki rounds an event timestamp up to the next UTC boundary, leaving an exact
hour unchanged. An event at 12:15 can therefore use a price observed after
the event and up to 13:00. Consumers requiring only information available at
the event time should account for this distinction.

## Reproduction and validation

Follow the [rebuild instructions](README.md) with the manifest's block number
and a fresh cache. Verify the block hash against the manifest. Each file covers
one UTC calendar year, inclusive of January 1 and exclusive of the next January 1.
Compare decompressed rows when gzip library versions differ. The manifest's
SHA-256 values apply to the compressed bytes.

Run `uv run --no-project --with-requirements requirements.txt pytest tests/test_generate_chainlink_prices.py`
to check sampling, phase changes, file hashes, row counts, ordering and hour alignment.
