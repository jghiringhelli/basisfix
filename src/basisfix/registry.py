"""Static registry of Arbitrum tokens, protocol contracts and event signatures.

Single source of truth for how an address is treated by the classifier. Anything not
listed as a token is spam (airdrop/poisoning tokens are common on this wallet).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from eth_utils import keccak

# Markers appended to debt-token keys in TxFlow.tokens.
DEBT_MINT_SUFFIX = ":mint"
DEBT_BURN_SUFFIX = ":burn"


class TokenKind(StrEnum):
    """Role a token plays for tax purposes."""

    BASE = "base"
    ATOKEN = "atoken"
    DEBT = "debt"


@dataclass(frozen=True)
class TokenInfo:
    """Whitelisted token metadata."""

    key: str
    asset_class: str
    decimals: int
    kind: TokenKind


STABLE_CLASS = "USD"
NATIVE_CLASS = "ETH"
NATIVE_DECIMALS = 18

TOKENS: dict[str, TokenInfo] = {
    "0x82af49447d8a07e3bd95bd0d56f35241523fbab1": TokenInfo("WETH", "ETH", 18, TokenKind.BASE),
    "0xe50fa9b3c56ffb159cb0fca61f5c9d750e8128c8": TokenInfo("aWETH", "ETH", 18, TokenKind.ATOKEN),
    "0x0c84331e39d6658cd6e6b9ba04736cc4c4734351": TokenInfo(
        "debt:ETH", "ETH", 18, TokenKind.DEBT
    ),
    "0x2f2a2543b76a4166549f7aab2e75bef0aefc5b0f": TokenInfo("WBTC", "BTC", 8, TokenKind.BASE),
    "0x41cfe8819f0b53e9e99a0d0d66aec94fe19159fc": TokenInfo("BBTC", "BTC", 8, TokenKind.BASE),
    "0x078f358208685046a11c85e8ad32895ded33a249": TokenInfo("aWBTC", "BTC", 8, TokenKind.ATOKEN),
    "0xf97f4df75117a78c1a5a0dbb814af92458539fb4": TokenInfo("LINK", "LINK", 18, TokenKind.BASE),
    "0x191c10aa4af7c30e871e70c95db0e4eb77237530": TokenInfo(
        "aLINK", "LINK", 18, TokenKind.ATOKEN
    ),
    "0x912ce59144191c1204e64559fe8253a0e49e6548": TokenInfo("ARB", "ARB", 18, TokenKind.BASE),
    "0x6533afac2e7bccb20dca161449a13a32d391fb00": TokenInfo("aARB", "ARB", 18, TokenKind.ATOKEN),
    "0xaf88d065e77c8cc2239327c5edb3a432268e5831": TokenInfo("USDC", "USD", 6, TokenKind.BASE),
    "0xff970a61a04b1ca14834a43f5de4533ebddb5cc8": TokenInfo("USDC.e", "USD", 6, TokenKind.BASE),
    "0xfd086bc7cd5c481dcc9c85ebe478a1c0b69fcbb9": TokenInfo("USDT0", "USD", 6, TokenKind.BASE),
    "0x724dc807b04555b71ed48a6896b6f41593b8c637": TokenInfo("aUSDC", "USD", 6, TokenKind.ATOKEN),
    "0xf611aeb5013fd2c0511c9cd55c7dc5c1140741a6": TokenInfo(
        "debt:USD", "USD", 6, TokenKind.DEBT
    ),
    "0xfccf3cabbe80101232d343252614b6a3ee81c989": TokenInfo(
        "debt:USD.e", "USD", 6, TokenKind.DEBT
    ),
}

AAVE_POOL = "0x794a61358d6845594f94dc1db02a252b5b4814ad"
AAVE_CONTRACTS: frozenset[str] = frozenset(
    {
        AAVE_POOL,
        "0x5283beced7adf6d003225c13896e536f2d4264ff",  # WrappedTokenGatewayV3
        "0x5760e34c4003752329bc77790b1de44c2799f8c3",  # WrappedTokenGatewayV3 (older)
    }
    | {address for address, info in TOKENS.items() if info.kind is not TokenKind.BASE}
)

UNISWAP_V3_NPM = "0xc36442b4a4522e871399cd717abdd847ab11fe88"
REVERT_VAULT = "0x74e6afef5705beb126c6d3bf46f8fad8f3e07825"
UNISWAP_V4_POSITION_MANAGER = "0xd88f38f930b7952f2db2432cb002e7abbf3dd869"
LP_CONTRACTS: frozenset[str] = frozenset(
    {
        UNISWAP_V3_NPM,
        REVERT_VAULT,
        UNISWAP_V4_POSITION_MANAGER,
        "0x511cebfafd4cbd364d643b1b7edfa5d6dd831349",  # Revert V3Utils
        "0xcfd55ac7647454ea0f7c4c9ec231e0a282b30980",  # Revert V3Utils
        "0x410b72ccfeacbb20a31785edaa358d25a07e143d",  # Revert V3Utils
        "0xbf913d29365f2a72a995b9573edb0ce8a0f0bd8a",  # Revert V3Automation
    }
)

SWAP_CONTRACTS: frozenset[str] = frozenset(
    {
        "0xa669e7a0d4b3e4fa48af2de86bd4cd7126be4e13",  # OdosRouterV2
        "0x6a000f20005980200259b80c5102003040001068",  # ParaSwap AugustusV6
        "0xa51afafe0263b40edaef0df8781ea9aa03e381a3",  # Uniswap UniversalRouter
        "0x6131b5fae19ea4f9d964eac0408e4408b66337b5",  # KyberSwap MetaAggregationRouterV2
        "0x68b3465833fb72a70ecdf485e0e4c7bd8665fc45",  # Uniswap SwapRouter02
        "0xe592427a0aece92de3edee1f18e0157c05861564",  # Uniswap SwapRouter
    }
)

BRIDGE_CONTRACTS: frozenset[str] = frozenset(
    {
        "0x1231deb6f5749ef6ce6943a275a1d3e7486f4eae",  # LI.FI Diamond
        "0xe35e9842fceaca96570b734083f4a58e8f7c5f2a",  # Across SpokePool
        "0x2df1c51e09aecf9cacb7bc98cb1742757f163df7",  # Hyperliquid Bridge2
        "0x23981fc34e69eedfe2bd9a0a9fcb0719fe09dbfc",  # cross-chain bridge router (to Polygon)
    }
)

ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"

# Coinbase Exchange product per priced asset class.
PRICE_PRODUCTS: dict[str, str] = {
    "ETH": "ETH-USD",
    "BTC": "BTC-USD",
    "LINK": "LINK-USD",
    "ARB": "ARB-USD",
    "POL": "POL-USD",
    "NEAR": "NEAR-USD",
    "PAXG": "PAXG-USD",
    "AIOZ": "AIOZ-USD",
    "IMX": "IMX-USD",
    "SUPER": "SUPER-USD",
    "LTC": "LTC-USD",
}


def _topic(signature: str) -> str:
    """Return the 0x-prefixed keccak topic for an event signature."""
    return "0x" + keccak(text=signature).hex()


TOPIC_ERC20_TRANSFER = _topic("Transfer(address,address,uint256)")
TOPIC_LIQUIDATION_CALL = _topic(
    "LiquidationCall(address,address,address,uint256,uint256,address,bool)"
)
TOPIC_INCREASE_LIQUIDITY = _topic("IncreaseLiquidity(uint256,uint128,uint256,uint256)")
TOPIC_DECREASE_LIQUIDITY = _topic("DecreaseLiquidity(uint256,uint128,uint256,uint256)")
TOPIC_COLLECT = _topic("Collect(uint256,address,uint256,uint256)")
TOPIC_POOL_MINT = _topic("Mint(address,address,int24,int24,uint128,uint256,uint256)")
TOPIC_REVERT_ADD = _topic("Add(uint256,address,uint256)")
TOPIC_REVERT_LIQUIDATE = _topic(
    "Liquidate(uint256,address,address,uint256,uint256,uint256,uint256,uint256,uint256)"
)

POSITION_TOPICS: dict[str, str] = {
    TOPIC_INCREASE_LIQUIDITY: "IncreaseLiquidity",
    TOPIC_DECREASE_LIQUIDITY: "DecreaseLiquidity",
    TOPIC_COLLECT: "Collect",
}
