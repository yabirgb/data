"""Generate yearly USD files from Ethereum mainnet Chainlink proxy rounds.

Set ETHEREUM_RPC_URL to an archive RPC endpoint. See prices/README.md for usage.
"""

import argparse
import gzip
import json
import os
import time
from collections import defaultdict
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from itertools import batched
from pathlib import Path
from typing import Final

import requests
from eth_abi import decode, encode

# Verified with phaseId() at the transition block and the preceding block.
# ETH/BTC phase 1 used legacy contracts without readable getRoundData history.
UPGRADES: Final = (12187957, 12453813, 17217055, 20822021)
FEEDS: Final = {
    'ETH': ('0x5f4eC3Df9cbd43714FE2740f5E3616155c5b8419', 2, (11008985, *UPGRADES)),
    'BTC': ('0xF4030086522a5bEEa4988F8cA5B36dbC97BeE88c', 2, (10926166, *UPGRADES)),
    'SOL': ('0x4ffC43a60e009B551865A93d232E33Fce9f01507', 1, (20464443,)),
}
# The original Multicall contract was already deployed at the earliest snapshot.
MULTICALL: Final = '0xeefba1e63905ef1d7acba5a8513c70307c1ce441'
ROUND_TYPES: Final = ['uint80', 'int256', 'uint256', 'uint256', 'uint80']
HOUR: Final = 3600


# These historical getRoundData calls revert individually at the end of phase 2.
# Exclude only the verified gaps. Unexpected failures must stop the build.
UNAVAILABLE: Final = {
    ('ETH', 2): {4557, 5137},
    ('BTC', 2): {9685, *range(11570, 11710), 11712, 11713, 11715, 11716, 11718, 11720},
}
Observation = tuple[int, int, int]  # available, updatedAt, answer in 1e-8 USD


class Ethereum:
    def __init__(self) -> None:
        self.url = os.environ['ETHEREUM_RPC_URL']
        self.session = requests.Session()

    def rpc(self, method, params):
        # Never propagate provider messages or requests exceptions containing the RPC URL.
        for attempt in range(7):
            try:
                response = self.session.post(self.url, json={
                    'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params,
                }, timeout=60, allow_redirects=False)
                if response.status_code == 200:
                    payload = response.json()
                    if payload.get('result') is not None:
                        return payload['result']
                    code = payload.get('error', {}).get('code')
                    if code != -32005:
                        number = code if isinstance(code, int) else 0
                        raise RuntimeError(f'{method} failed (RPC code {number})')
                elif response.status_code < 500 and response.status_code != 429:
                    raise RuntimeError(f'{method} failed (HTTP {response.status_code})')
            except requests.RequestException:
                pass
            time.sleep(min(2 ** attempt, 15))
        raise RuntimeError(f'{method} failed after retries')

    def call(self, address: str, data: str, block: int) -> bytes:
        result = self.rpc('eth_call', [{'to': address, 'data': data}, hex(block)])
        return bytes.fromhex(result[2:])

    def latest(self, proxy: str, block: int) -> int:
        return decode(ROUND_TYPES, self.call(proxy, '0xfeaf968c', block))[0]

    def rounds(self, proxy: str, block: int, ids: tuple[int, ...]) -> list:
        calls = [(proxy, bytes.fromhex('9a6fc8f5') + n.to_bytes(32)) for n in ids]
        data = '0x252dba42' + encode(['(address,bytes)[]'], [calls]).hex()
        raw = self.call(MULTICALL, data, block)
        height, results = decode(['uint256', 'bytes[]'], raw)
        if height != block or len(results) != len(ids):
            raise ValueError('Incomplete Multicall response')
        return [decode(ROUND_TYPES, item) for item in results]


def observations(rpc: Ethereum, symbol: str, block: int, cache: Path) -> Iterator[Observation]:
    proxy, phase, upgrades = FEEDS[symbol]
    if int.from_bytes(rpc.call(proxy, '0x313ce567', block)) != 8:
        raise ValueError(f'Unexpected decimals for {symbol}')

    activation = 0
    for end in (*upgrades, block + 1):
        if end > block + 1:
            raise ValueError('Snapshot predates a configured feed upgrade')
        last = rpc.latest(proxy, end - 1)
        if last >> 64 != phase:
            raise ValueError(f'Check {symbol} phase boundaries at block {end - 1}')
        first = (phase << 64) + 1
        if activation:
            first = rpc.latest(proxy, activation)
            if first >> 64 != phase or first > last:
                raise ValueError(f'Invalid {symbol} phase start at {activation}')

        print(f'{symbol} phase {phase}: {last - first + 1} rounds', flush=True)
        path = cache / f'{proxy}-{phase}.json'
        stored = {r[0]: r for r in json.loads(path.read_bytes())} if path.exists() else {}
        skipped = UNAVAILABLE.get((symbol, phase), set())
        ids = [n for n in range(first, last + 1) if n - (phase << 64) not in skipped]
        for batch in batched((n for n in ids if n not in stored), 500):
            for expected, row in zip(batch, rpc.rounds(proxy, end - 1, batch), strict=True):
                if row[0] != expected:
                    raise ValueError('Unexpected Chainlink round id')
                stored[expected] = row

        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps([stored[n] for n in ids]))
        temporary.replace(path)
        lower = 0
        if activation:
            header = rpc.rpc('eth_getBlockByNumber', [hex(activation), False])
            lower = int(header['timestamp'], 16)
        for n in ids:
            _, answer, _, updated, answered = stored[n]
            if answered == n and updated > 0 and answer > 0:
                yield max(lower, updated), updated, answer

        activation = end
        phase += 1


def hourly(rounds: Iterable[Observation], cutoff: int) -> dict[int, int]:
    """Take the last fresh answer available at each UTC hour. Never bridge empty hours."""
    prices = {}
    previous = 0
    for available, updated, answer in rounds:
        if available < previous or updated > available or available > cutoff:
            raise ValueError('Unexpected Chainlink timestamp')
        previous = available
        hour = available + (-available % HOUR)
        if hour <= cutoff and hour - updated < HOUR:
            prices[hour] = answer
    return prices


def write_prices(output: Path, series: dict, snapshot: dict) -> None:
    assets = {}
    files = {}
    for symbol, prices in series.items():
        if not prices:
            raise ValueError(f'No prices for {symbol}')
        years = defaultdict(list)
        for ts, answer in sorted(prices.items()):
            year = datetime.fromtimestamp(ts, UTC).year
            years[year].append(f'{ts},{Decimal(answer).scaleb(-8):f}\n')

        chunks = []
        assets[symbol] = {'USD': chunks}
        for year, rows in years.items():
            path = f'chainlink/{symbol}/USD-{year}.csv.gz'
            data = gzip.compress(
                ('timestamp,price\n' + ''.join(rows)).encode(), mtime=0, compresslevel=9,
            )
            files[path] = data
            chunks.append({
                'source': 'chainlink', 'pair': symbol + 'USD', 'proxy': FEEDS[symbol][0],
                'interval': HOUR, 'price_type': 'asof',
                'start': int(datetime(year, 1, 1, tzinfo=UTC).timestamp()),
                'end': int(datetime(year + 1, 1, 1, tzinfo=UTC).timestamp()),
                'path': path, 'sha256': sha256(data).hexdigest(),
                'rows': len(rows), 'size': len(data),
            })

    index = {'version': 1, 'ethereum': snapshot, 'assets': assets}
    files['index_v1.json'] = (json.dumps(index, indent=2) + '\n').encode()
    for name, data in files.items():
        target = output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def generate(output: Path, cache: Path, block: int | None) -> None:
    rpc = Ethereum()
    if rpc.rpc('eth_chainId', []) != '0x1':
        raise ValueError('Expected Ethereum mainnet')
    head = rpc.rpc('eth_getBlockByNumber', ['finalized', False])
    if block is not None:
        if block > int(head['number'], 16):
            raise ValueError('Block is not finalized')
        head = rpc.rpc('eth_getBlockByNumber', [hex(block), False])
    block = int(head['number'], 16)
    cutoff = int(head['timestamp'], 16)
    series = {s: hourly(observations(rpc, s, block, cache), cutoff) for s in FEEDS}
    write_prices(output, series, {'block': block, 'hash': head['hash'], 'timestamp': cutoff})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('-o', '--output', type=Path, default=Path('prices'))
    parser.add_argument('--cache', type=Path, default=Path.home() / '.cache/rotki-chainlink')
    parser.add_argument('--block', type=int)
    args = parser.parse_args()
    generate(args.output, args.cache, args.block)
