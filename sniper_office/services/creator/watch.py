"""Portal quote calldata and the atomic capture save shared by the creator collectors."""
import json
import os
import tempfile

from ._abi import encode
from ._abi import keccak

from .linked import MAX_BYTES
from ._proofs import _hex

ZERO = '0x'+'0'*40
READ_METHODS = frozenset({'eth_chainId','eth_blockNumber','eth_getBlockByNumber','eth_getLogs',
    'eth_getTransactionByBlockHashAndIndex','eth_getBlockReceipts','eth_call'})


def portal_quote_data(input_token, output_token, amount):
    """Official IPortal quoteExactInput(QuoteExactInputParams), three static words.

    https://github.com/flap-sh/FlapVaultExample/blob/main/src/flap/IPortal.sol
    This is a quote, never swap calldata, a floor, or a funded transaction.
    """
    input_token,output_token=_hex(input_token,20),_hex(output_token,20)
    if type(amount) is not int or not 0<amount<2**256:
        raise ValueError('invalid_quote_amount')
    selector=keccak(text='quoteExactInput((address,address,uint256))')[:4]
    return '0x'+(selector+encode(['(address,address,uint256)'],[(input_token,output_token,amount)])).hex()


def _save(path, capture):
    raw=json.dumps(capture,allow_nan=False).encode()
    if len(raw)>MAX_BYTES:raise ValueError('capture_too_large')
    fd,temporary=tempfile.mkstemp(prefix='.'+path.name,dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as handle:
            handle.write(raw);handle.flush();os.fsync(handle.fileno())
        os.replace(temporary,path)
    finally:
        if os.path.exists(temporary):os.unlink(temporary)
