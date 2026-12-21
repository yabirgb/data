import gzip
import json
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import requests
from eth_abi import encode

from scripts.generate_chainlink_prices import (
    FEEDS,
    ROUND_TYPES,
    Ethereum,
    hourly,
    observations,
    write_prices,
)


def test_sampling():
    assert hourly([
        (1, 1, 10), (3600, 3600, 20), (3601, 3601, 30),
        (7201, 7200, 40), (10801, 10801, 50),
    ], cutoff=11000) == {3600: 20, 7200: 30}


def test_unsorted_rounds():
    with pytest.raises(ValueError, match='timestamp'):
        hourly([(12, 12, 100), (10, 10, 200)], cutoff=3600)


def test_proxy_transition_and_cache(tmp_path):
    rpc = Mock()
    rpc.call.return_value = b'\x08'
    first, second = 1 << 64, 2 << 64
    rpc.latest.side_effect = [first + 2, second + 3, second + 2] * 2
    rpc.rpc.return_value = {'timestamp': hex(3601)}
    rpc.rounds.side_effect = [
        [(first + 1, 10, 1, 1, first + 1), (first + 2, 20, 2, 2, first + 1)],
        [(second + 2, 30, 3, 3500, second + 2), (second + 3, 40, 4, 7500, second + 3)],
    ]
    with patch.dict(FEEDS, {'SOL': ('proxy', 1, (100,))}):
        for _ in range(2):
            assert list(observations(rpc, 'SOL', 200, tmp_path)) == [
                (1, 1, 10), (3601, 3500, 30), (7500, 7500, 40),
            ]
    assert [call.args[1] for call in rpc.rounds.call_args_list] == [99, 200]


def test_unexpected_phase(tmp_path):
    rpc = Mock()
    rpc.call.return_value = b'\x08'
    rpc.latest.return_value = 3 << 64
    with pytest.raises(ValueError, match='phase boundaries'):
        list(observations(rpc, 'SOL', 26000000, tmp_path))


def test_rpc_errors_do_not_include_credentials(monkeypatch):
    monkeypatch.setenv('ETHEREUM_RPC_URL', 'https://example.invalid/private-value')
    rpc = Ethereum()
    with (
        patch.object(rpc.session, 'post', side_effect=requests.Timeout(rpc.url)),
        patch('scripts.generate_chainlink_prices.time.sleep'),
        pytest.raises(RuntimeError, match='failed after retries') as exc,
    ):
        rpc.rpc('eth_chainId', [])
    assert 'private-value' not in str(exc.value)


def test_multicall(monkeypatch):
    monkeypatch.setenv('ETHEREUM_RPC_URL', 'https://example.invalid')
    rpc = Ethereum()
    row = (1, 42, 100, 110, 1)
    raw = encode(['uint256', 'bytes[]'], [100, [encode(ROUND_TYPES, row)]])
    with patch.object(rpc, 'call', return_value=raw):
        assert rpc.rounds(FEEDS['BTC'][0], 100, (1,)) == [row]
        with pytest.raises(ValueError, match='Incomplete'):
            rpc.rounds(FEEDS['BTC'][0], 101, (1,))


def test_year_boundary(tmp_path):
    write_prices(tmp_path, {'ETH': {1735686000: 123456789, 1735689600: 123}}, {})
    files = sorted(tmp_path.rglob('*.gz'))
    assert [path.name for path in files] == ['USD-2024.csv.gz', 'USD-2025.csv.gz']
    assert gzip.decompress(files[0].read_bytes()) == b'timestamp,price\n1735686000,1.23456789\n'


def test_published_prices():
    root = Path('prices')
    index = json.loads((root / 'index_v1.json').read_bytes())
    assert index['version'] == 1
    assert index['assets'].keys() == FEEDS.keys()
    expected = set()
    for symbol, quotes in index['assets'].items():
        previous = 0
        for chunk in quotes['USD']:
            path = root / chunk['path']
            expected.add(path)
            assert chunk['source'] == 'chainlink'
            assert chunk['proxy'] == FEEDS[symbol][0]
            assert chunk['pair'] == symbol + 'USD'
            assert chunk['interval'] == 3600
            assert chunk['price_type'] == 'asof'
            data = path.read_bytes()
            assert len(data) == chunk['size']
            assert sha256(data).hexdigest() == chunk['sha256']
            header, *rows = gzip.decompress(data).decode().splitlines()
            assert header == 'timestamp,price'
            assert len(rows) == chunk['rows'] > 0
            for line in rows:
                raw, price = line.split(',')
                ts = int(raw)
                assert previous < ts <= index['ethereum']['timestamp']
                assert chunk['start'] <= ts < chunk['end']
                assert ts % 3600 == 0 and Decimal(price) > 0
                previous = ts
    assert expected == set(root.rglob('*.csv.gz'))
