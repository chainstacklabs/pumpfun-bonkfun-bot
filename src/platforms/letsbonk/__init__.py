"""letsbonk.fun: Raydium LaunchLab pools under letsbonk.fun's platform config."""

from typing import Final

from solders.pubkey import Pubkey

from interfaces.core import Platform
from platforms.launchlab import (
    LaunchLabAddressProvider,
    LaunchLabCurveManager,
    LaunchLabEventParser,
    LaunchLabInstructionBuilder,
)

# A config's name is whatever its creator typed, and many call themselves
# letsbonk.fun. These two are the ones Raydium lists that share a fee wallet.
PLATFORM_CONFIGS: Final[frozenset[Pubkey]] = frozenset(
    {
        Pubkey.from_string("FfYek5vEz23cMkWsdJwG2oa6EphsvXSHrGpdALN4g6W1"),
        Pubkey.from_string("BuM6KDpWiTcxvrpXywWFiw45R2RNH8WURdvqoTDV1BW4"),
    }
)


class LetsBonkAddressProvider(LaunchLabAddressProvider):
    """letsbonk.fun addresses."""

    @property
    def platform(self) -> Platform:
        """letsbonk.fun."""
        return Platform.LETS_BONK


class LetsBonkInstructionBuilder(LaunchLabInstructionBuilder):
    """letsbonk.fun trades."""

    @property
    def platform(self) -> Platform:
        """letsbonk.fun."""
        return Platform.LETS_BONK


class LetsBonkCurveManager(LaunchLabCurveManager):
    """letsbonk.fun pool reads."""

    @property
    def platform(self) -> Platform:
        """letsbonk.fun."""
        return Platform.LETS_BONK


class LetsBonkEventParser(LaunchLabEventParser):
    """letsbonk.fun launches."""

    PLATFORM_CONFIGS = PLATFORM_CONFIGS

    @property
    def platform(self) -> Platform:
        """letsbonk.fun."""
        return Platform.LETS_BONK


__all__ = [
    "LetsBonkAddressProvider",
    "LetsBonkCurveManager",
    "LetsBonkEventParser",
    "LetsBonkInstructionBuilder",
]
