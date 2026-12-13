"""Per-chain configuration: data endpoints, token whitelist and protocol contracts.

Arbitrum reuses :mod:`basisfix.registry` unchanged so its results stay reproducible.
Every other chain only lists the contracts the taxpayer's wallets actually touched.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from basisfix import registry
from basisfix.registry import TokenInfo, TokenKind

ACROSS_DEPOSIT_NOTE = "Across SpokePool"


@dataclass(frozen=True)
class ChainConfig:
    """Everything chain-specific the reconstructor needs.

    Attributes:
        name: Short chain name (also used in location labels).
        cache_subdir: Directory under the cache root for this chain's responses.
        rpc_url: Archive-capable JSON-RPC endpoint.
        explorer_api: Etherscan-compatible ``/api`` URL, or None to rebuild history
            from RPC only (nonce and balance bisection).
        log_block_span: Widest ``eth_getLogs`` span the RPC accepts.
        native_class: Asset class of the gas token.
        tokens: Whitelisted tokens by lower-cased address (anything else is ignored).
        aave_contracts / lp_contracts / swap_contracts / bridge_contracts: Contract sets
            used by the classifier, checked in that order.
        npm: Uniswap V3 NonfungiblePositionManager, if any.
        aave_pool: AAVE V3 pool (liquidation logs), if any.
        revert_vault: Revert Lend vault, if any.
        position_prefix: Lot-book key prefix for V3 positions on this chain.
        positions_from_logs: True to scan NPM logs per token id (needs wide getLogs);
            False to decode position events from receipts of the wallet's own txs.
        spam_tokens: Known airdrop/spam tokens (address -> symbol) listed for review.
    """

    name: str
    cache_subdir: str
    rpc_url: str
    explorer_api: str | None
    log_block_span: int
    native_class: str
    tokens: Mapping[str, TokenInfo]
    aave_contracts: frozenset[str] = frozenset()
    lp_contracts: frozenset[str] = frozenset()
    swap_contracts: frozenset[str] = frozenset()
    bridge_contracts: frozenset[str] = frozenset()
    npm: str | None = None
    aave_pool: str | None = None
    revert_vault: str | None = None
    position_prefix: str = "UNIV3#"
    positions_from_logs: bool = False
    spam_tokens: Mapping[str, str] = field(default_factory=dict)


def _base(key: str, asset_class: str, decimals: int) -> TokenInfo:
    return TokenInfo(key, asset_class, decimals, TokenKind.BASE)


ARBITRUM = ChainConfig(
    name="arbitrum",
    cache_subdir="chain",
    rpc_url="https://arb1.arbitrum.io/rpc",
    explorer_api="https://arbitrum.blockscout.com/api",
    log_block_span=10_000_000,
    native_class=registry.NATIVE_CLASS,
    tokens=registry.TOKENS,
    aave_contracts=registry.AAVE_CONTRACTS,
    lp_contracts=registry.LP_CONTRACTS,
    swap_contracts=registry.SWAP_CONTRACTS,
    bridge_contracts=registry.BRIDGE_CONTRACTS,
    npm=registry.UNISWAP_V3_NPM,
    aave_pool=registry.AAVE_POOL,
    revert_vault=registry.REVERT_VAULT,
    positions_from_logs=True,
)

ETHEREUM = ChainConfig(
    name="ethereum",
    cache_subdir="chain_ethereum",
    rpc_url="https://eth.drpc.org",
    explorer_api="https://api.routescan.io/v2/network/mainnet/evm/1/etherscan/api",
    log_block_span=10_000,
    native_class="ETH",
    tokens={
        "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2": _base("WETH", "ETH", 18),
        "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599": _base("WBTC", "BTC", 8),
        "0x9be89d2a4cd102d8fecc6bf9da793be995c22541": _base("BBTC", "BTC", 8),
        "0x514910771af9ca656af840dff83e8264ecf986ca": _base("LINK", "LINK", 18),
        "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48": _base("USDC", "USD", 6),
        "0xdac17f958d2ee523a2206206994597c13d831ec7": _base("USDT", "USD", 6),
        "0x85f17cf997934a597031b2e18a9ab6ebd4b9f6a4": _base("NEAR", "NEAR", 24),
        "0x45804880de22913dafe09f4980848ece6ecbaf78": _base("PAXG", "PAXG", 18),
        "0x626e8036deb333b408be468f951bdb42433cbf18": _base("AIOZ", "AIOZ", 18),
        "0xf57e7e7c23978c3caec3c3548e3d615c346e79ff": _base("IMX", "IMX", 18),
        "0xe53ec727dbdeb9e2d5456c3be40cff031ab40a55": _base("SUPER", "SUPER", 18),
        "0xf94e7d0710709388bce3161c32b4eea56d3f91cc": _base("DSYNC", "DSYNC", 18),
        "0xb2617246d0c6c0087f18703d576831899ca94f01": _base("ZIG", "ZIG", 18),
        "0x5a3e6a77ba2f983ec0d371ea3b475f8bc0811ad5": _base("0X0", "0X0", 9),
        "0x2e44f3f609ff5aa4819b323fd74690f07c3607c4": _base("PIN", "PIN", 18),
    },
    lp_contracts=frozenset({registry.UNISWAP_V3_NPM}),
    swap_contracts=frozenset({
        "0x6a000f20005980200259b80c5102003040001068",  # ParaSwap AugustusV6
        "0x881d40237659c251811cec9c364ef91dc08d300c",  # MetaMask Swaps router
        "0x3fc91a3afd70395cd496c647d5a6cc9d4b2b7fad",  # Uniswap UniversalRouter
    }),
    bridge_contracts=frozenset({
        "0x5c7bcd6e7de5423a257d81b442095a1a6ced35c5",  # Across SpokePool
        "0x72ce9c846789fdb6fc1f34ac4ad25dd9ef7031ef",  # Arbitrum L1 GatewayRouter
        "0xa3a7b6f88361f48403514059f1f16c8e78d60eec",  # Arbitrum L1 ERC20 gateway
        "0x4dbd4fc535ac27206064b68ffcf827b0a60bab3f",  # Arbitrum Delayed Inbox
        "0x1231deb6f5749ef6ce6943a275a1d3e7486f4eae",  # LI.FI Diamond
    }),
    npm=registry.UNISWAP_V3_NPM,
    position_prefix="ETH:UNIV3#",
    spam_tokens={
        "0x66a3c2fa3e467aa586e90912f977e648589cabaf": "AICC",
        "0x142197e542380737024d122b291d17478d1f81d0": "CSS",
        "0x9d24364b97270961b2948734afe8d58832efd43a": "FAM",
    },
)

BASE = ChainConfig(
    name="base",
    cache_subdir="chain_base",
    rpc_url="https://gateway.tenderly.co/public/base",
    explorer_api=None,
    log_block_span=1_000,
    native_class="ETH",
    tokens={
        "0x4200000000000000000000000000000000000006": _base("WETH", "ETH", 18),
        "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913": _base("USDC", "USD", 6),
        "0xd9aaec86b65d86f6a7b5b1b0c42ffa531710b6ca": _base("USDbC", "USD", 6),
    },
    lp_contracts=frozenset({"0x03a520b32c04bf3beef7beb72e919cf822ed34f1"}),
    swap_contracts=frozenset({"0x3fc91a3afd70395cd496c647d5a6cc9d4b2b7fad"}),
    bridge_contracts=frozenset({"0x09aea4b2242abc8bb4bb78d537a67a245a7bec64"}),
    npm="0x03a520b32c04bf3beef7beb72e919cf822ed34f1",
    position_prefix="BASE:UNIV3#",
)

POLYGON = ChainConfig(
    name="polygon",
    cache_subdir="chain_polygon",
    rpc_url="https://gateway.tenderly.co/public/polygon",
    explorer_api="https://polygon.blockscout.com/api",
    log_block_span=1_000,
    native_class="POL",
    tokens={
        "0x0d500b1d8e8ef31e21c99d1db9a6444d3adf1270": _base("WPOL", "POL", 18),
        "0xc2132d05d31c914a87c6611c10748aeb04b58e8f": _base("USDT0", "USD", 6),
        "0x3c499c542cef5e3811e1192ce70d8cc03d5c3359": _base("USDC", "USD", 6),
        "0x2791bca1f2de4661ed88a30c99a7a9449aa84174": _base("USDC.e", "USD", 6),
        "0x2d1838eb7ebb6ae8b1288872f9704e3400ee8b20": _base("Reental-NPL-1", "REENTAL-NPL-1", 18),
        "0x1998bc7570ae301154e0c3017acbb200b87ad1af": _base("Reental-IDX-1", "REENTAL-IDX-1", 18),
        "0xcc4c1ce8d335bd40a0acf17b9ab08c030cc299aa": _base("Reental-PRO-100", "REENTAL-PRO-100",
                                                            18),
        "0x27ab6e82f3458edbc0703db2756391b899ce6324": _base("RNT", "RNT", 18),
    },
    swap_contracts=frozenset({"0x0a7eee7f66a10448667d086f17a8626746f4544d"}),  # Reental sale
    bridge_contracts=frozenset({"0x9295ee1d8c5b022be115a2ad3c30c72e34e7f096"}),  # Across
)

CHAINS: dict[str, ChainConfig] = {
    chain.name: chain for chain in (ARBITRUM, ETHEREUM, BASE, POLYGON)
}
