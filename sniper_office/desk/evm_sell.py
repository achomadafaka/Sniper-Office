"""Host-only, keyless exact-pair sell viability and tax estimate for supported EVM pools."""
import re
from urllib.parse import urlencode

from . import chains as CH, feed as F

CHAIN_IDS = {'ethereum': 1, 'bsc': 56, 'base': 8453}
ADDRESS = re.compile(r'0x[0-9a-fA-F]{40}\Z')
SOURCE = 'honeypot.is:simulation'
URL = 'https://api.honeypot.is/v2/IsHoneypot'


def probe(net, network, mint, pool, at):
    def unknown(reason):
        return F.check('unknown', reason, SOURCE, at)

    chain_id = CHAIN_IDS.get(network)
    if chain_id is None:
        return unknown('unsupported_network')
    if not all(isinstance(value, str) and ADDRESS.fullmatch(value) for value in (mint, pool)):
        return unknown('unsupported_pair_identity')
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
