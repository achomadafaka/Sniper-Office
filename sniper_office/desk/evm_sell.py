"""Host-only, keyless EVM sell viability and tax evidence, bound to the requested pair."""
from urllib.parse import urlencode

from . import chains as CH, feed as F

CHAIN_IDS = {'ethereum': 1, 'bsc': 56, 'base': 8453}
SOURCE = 'honeypot.is:simulation'
URL = 'https://api.honeypot.is/v2/IsHoneypot'
SECURITY_URL = 'https://api.gopluslabs.io/api/v1/token_security/'
SECURITY_SOURCE = 'goplus:token_security'
SECURITY_KILLS = ('is_honeypot', 'cannot_buy', 'cannot_sell_all')
SECURITY_RESTRICTIONS = ('transfer_pausable', 'trading_cooldown', 'is_blacklisted')


def probe(net, network, mint, pool, at):
    chain_id = CHAIN_IDS.get(network)
    if chain_id is None:
        return F.check('unknown', 'unsupported_network', SOURCE, at)
    if not all(isinstance(value, str) and CH.EVM_ADDRESS.fullmatch(value) for value in (mint, pool)):
        return F.check('unknown', 'unsupported_pair_identity', SOURCE, at)
    primary = _simulation(net, chain_id, mint, pool, at)
    if primary['reason'] != 'http_404':
        return primary
    fallback = _token_security(net, chain_id, mint, pool, at)
    return dict(fallback, sources=[primary, fallback])


def _simulation(net, chain_id, mint, pool, at):
    def unknown(reason):
        return F.check('unknown', reason, SOURCE, at)

    doc, why = net.get(URL + '?' + urlencode(dict(chainID=chain_id, address=mint, pair=pool)))
    if not isinstance(doc, dict):
        return unknown(why or 'simulation_unavailable')
    chain = doc.get('chain')
    token = doc.get('token')
    if (not isinstance(chain, dict) or str(chain.get('id')) != str(chain_id)
            or not isinstance(token, dict) or not CH.same_address(token.get('address'), mint)
            or not CH.same_address(doc.get('pairAddress'), pool)):
        return unknown('simulation_identity_mismatch')
    detected = doc.get('honeypotResult')
    if not isinstance(detected, dict):
        return unknown('honeypot_status_unknown')
    if detected.get('isHoneypot') is True:
        return F.check('kill', 'simulated_sell_blocked', SOURCE, at)
    sim = doc.get('simulationResult')
    if detected.get('isHoneypot') is not False or doc.get('simulationSuccess') is not True or not isinstance(sim, dict):
        return unknown('simulation_failed')
    if sim.get('maxBuy') is not None or sim.get('maxSell') is not None:
        return unknown('simulation_trade_limit_unverified')
    buy, sell = F.num(sim.get('buyTax')), F.num(sim.get('sellTax'))
    if buy is None or sell is None or not (0 <= buy <= 100 and 0 <= sell <= 100):
        return unknown('simulation_tax_unknown')
    loss = round(buy + sell - buy * sell / 100., 8)
    return F.check('pass', 'simulated_both_legs', SOURCE, at, round_trip_loss_pct=loss,
                   measurement='combined_simulated_buy_sell_tax; excludes gas and size-specific price impact')


def _fraction(value):
    number = F.num(value) if type(value) in (int, float, str) else None
    return number if number is not None and 0 <= number <= 1 else None


def _token_security(net, chain_id, mint, pool, at):
    def receipt(status, reason, **facts):
        return F.check(status, reason, SECURITY_SOURCE, at, **facts)

    doc, why = net.get(SECURITY_URL + str(chain_id) + '?' + urlencode(dict(contract_addresses=mint.lower())))
    if why or not isinstance(doc, dict):
        return receipt('unknown', why or 'token_security_unavailable')
    if type(doc.get('code')) is not int or doc['code'] != 1:
        return receipt('unknown', 'token_security_incomplete', provider_code=F.num(doc.get('code')))
    results = doc.get('result')
    token = results.get(mint.lower()) if isinstance(results, dict) else None
    if not isinstance(token, dict) or ('chain_id' in token and str(token['chain_id']) != str(chain_id)):
        return receipt('unknown', 'token_security_identity_unverified')
    flags = {key: token[key] for key in (*SECURITY_KILLS, *SECURITY_RESTRICTIONS, 'is_in_dex') if token.get(key) in ('0', '1')}
    facts = dict(flags=flags, chain_id=chain_id, token=mint.lower())
    for key, reason in zip(SECURITY_KILLS, ('honeypot', 'cannot_buy', 'cannot_sell_all')):
        if flags.get(key) == '1':
            return receipt('kill', 'token_security_' + reason, **facts)
    buy, sell, transfer = (_fraction(token.get(key)) for key in ('buy_tax', 'sell_tax', 'transfer_tax'))
    facts.update(buy_tax_fraction=buy, sell_tax_fraction=sell, transfer_tax_fraction=transfer)
    if 1. in (buy, sell, transfer):
        return receipt('kill', 'token_security_prohibitive_tax', **facts)

    # GoPlus describes token-level restrictions and taxes. Its DEX list separately confirms the pair.
    dex = token.get('dex')
    matches = [row for row in dex if isinstance(row, dict) and CH.same_address(row.get('pair'), pool)] if isinstance(dex, list) else []
    if len(matches) != 1 or flags.get('is_in_dex') != '1':
        return receipt('unknown', 'token_security_pair_unverified', **facts)
    facts.update(pair=pool.lower(), pool_fee_fraction=_fraction(matches[0].get('pool_fee')), reported_pools=len(dex))
    if len(dex) == 1 and buy is not None and sell is not None:
        facts.update(round_trip_loss_pct=round(100. * (buy + sell - buy * sell), 8),
                     measurement='token-level reported buy and sell tax; excludes pool fee, gas, and size-specific price impact')
    if any(flags.get(key) == '1' for key in SECURITY_RESTRICTIONS):
        return receipt('unknown', 'token_security_transfer_restrictions', **facts)
    if any(flags.get(key) != '0' for key in (*SECURITY_KILLS, *SECURITY_RESTRICTIONS)):
        return receipt('unknown', 'token_security_flags_unknown', **facts)
    if len(dex) != 1:
        return receipt('unknown', 'token_security_tax_pair_unverified', **facts)
    if buy is None or sell is None or transfer is None:
        return receipt('unknown', 'token_security_tax_unknown', **facts)
    return receipt('pass', 'token_security_both_legs', **facts)
