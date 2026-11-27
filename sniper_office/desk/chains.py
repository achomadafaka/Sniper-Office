"""Chain names for the multi-chain desk: J7's networkId / network name -> DexScreener chainId (+ GeckoTerminal network id), address checks, per-chain size floors.
Ported from the source project's chain table (Solana 1399811149, BSC 56, Base 8453, Ethereum 1, the 4663 chain) with the same ids J7 relays. A chain not listed falls back to J7's own lowercase
network name as the DexScreener chainId; a name DexScreener does not know simply prices as unknown (no fill)."""
import re

# (J7 networkId, J7 network names) -> (DexScreener chainId, GeckoTerminal network or None)
TABLE = (
    (('1399811149', 'solana'), 'solana', 'solana'),
    (('56', 'bnb', 'bsc'), 'bsc', 'bsc'),
    (('8453', 'base'), 'base', 'base'),
    (('1', 'ethereum', 'eth'), 'ethereum', 'eth'),
    (('4663', 'robinhood'), 'robinhood', None),
    (('42161', 'arbitrum'), 'arbitrum', 'arbitrum'),
    (('137', 'polygon'), 'polygon', 'polygon_pos'),
    (('10', 'optimism'), 'optimism', 'optimism'),
    (('43114', 'avalanche', 'avax'), 'avalanche', 'avax'),
    (('146', 'sonic'), 'sonic', 'sonic'),
    (('99901', 'elysium'), 'elysium', 'elysium'),
    (('143', 'monad'), 'monad', 'monad'),
    (('999', 'hyperevm'), 'hyperevm', 'hyperevm'),
    (('sui',), 'sui', 'sui-network'),
)
BY_KEY = {k: (d, g) for keys, d, g in TABLE for k in keys}
GECKO = {d: g for _, d, g in TABLE}
FOMO = dict(solana='solana', bsc='bnb', base='base', ethereum='ethereum', monad='monad',
            robinhood='robinhood', arc='arc', elysium='elysium')
CHAIN = re.compile(r'[a-z0-9][a-z0-9_-]{1,31}\Z')
ADDRESS = re.compile(r'(?:0x[0-9a-fA-F]{40}|[A-Za-z0-9]{20,70})\Z')
EVM_ADDRESS = re.compile(r'0x[0-9a-fA-F]{40}\Z')
MOVE_TYPE = re.compile(r'(0x[0-9a-fA-F]{1,64})(::[A-Za-z_][A-Za-z0-9_]{0,63}::[A-Za-z_][A-Za-z0-9_]{0,63})\Z')
DEFAULT_MIN_USD = 200.   # the source project's absolute source-buy floor (MEMECOIN_REAL_MIN_SOURCE_BUY_USD, $200), the same on every chain


def chain_of(network_id=None, network=None):
    """The DexScreener chainId for a J7 token, or None when J7 gave neither field."""
    for v in (network_id, network):
        hit = BY_KEY.get(str(v).strip().lower()) if v not in (None, '') else None
        if hit:
            return hit[0]
    name = str(network or '').strip().lower()
    return name if CHAIN.match(name) else None


def valid_chain(chain):
    return isinstance(chain, str) and bool(CHAIN.match(chain))


def valid_address(addr):
    return isinstance(addr, str) and bool(ADDRESS.match(addr) or MOVE_TYPE.match(addr))


def fomo_url(chain, mint):
    slug = FOMO.get(chain)
    return f'https://fomo.family/tokens/{slug}/{mint}' if slug and valid_address(mint) else None


def same_address(a, b):
    """EVM addresses compare case-insensitively (checksummed vs lowercase); others exactly."""
    if not isinstance(a, str) or not isinstance(b, str):
        return False
    if '::' in a or '::' in b:
        left, right = MOVE_TYPE.fullmatch(a), MOVE_TYPE.fullmatch(b)
        return bool(left and right and int(left[1], 16) == int(right[1], 16) and left[2] == right[2])
    return a == b or (a[:2].lower() == '0x' and a.lower() == b.lower())


def gecko_network(chain):
    return GECKO.get(chain)


def min_usd(cfg, chain, trader=None):
    """Size floor in USD: the trader's own override, else the chain's, else cfg default, else the source project's $200."""
    if trader and trader.get('min_usd') is not None:
        return float(trader['min_usd'])
    per = cfg.get('min_usd') if isinstance(cfg.get('min_usd'), dict) else {}
    return float(per.get(chain, per.get('default', DEFAULT_MIN_USD)))
