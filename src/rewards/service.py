import asyncio
import logging
from collections import Counter
from typing import ClassVar, Iterable
from urllib.parse import urljoin

import aiohttp
from aiohttp import ClientSession
from sw_utils import Oracle, ProtocolConfig
from web3 import Web3
from web3.exceptions import ContractLogicError
from web3.types import Timestamp

from src.common.contracts import keeper_contract
from src.common.utils import aiohttp_fetch
from src.config.settings import NETWORK
from src.metrics import metrics
from src.rewards.typings import RewardVote, RewardVoteBody

logger = logging.getLogger(__name__)

REWARD_VOTE_URL_PATH = '/'
DEFAULT_CACHE_SIZE = 100


class RewardsCache:
    """
    Keeps oracle votes between the runs for a single rewards nonce.

    Purpose:
        An oracle returns only its latest vote, and oracles may vote for the same
        update timestamp at different times. A single run may therefore not see enough
        votes for any timestamp. The cache collects votes over several runs,
        so that votes for the same timestamp can add up to the threshold.

    Lifecycle:
        - Get the current cache with `get_or_create`, do not call the constructor directly.
        - A vote is signed for a single nonce, so a new nonce gets a new cache.
        - The cache is cleared after a successful update or a contract revert.
    """

    _current: ClassVar['RewardsCache | None'] = None

    def __init__(self, nonce: int) -> None:
        self.nonce = nonce
        self.data: dict[Timestamp, list[RewardVote]] = {}
        self.cache_size = DEFAULT_CACHE_SIZE

    @classmethod
    def get_or_create(cls, nonce: int) -> 'RewardsCache':
        """Return the current cache, or replace it with a new one if it has another nonce."""
        if cls._current is None or cls._current.nonce != nonce:
            cls._current = cls(nonce)
        return cls._current

    def update(self, votes: list[RewardVote]) -> None:
        for vote in votes:
            update_timestamp = vote.body.update_timestamp
            if not self.data.get(update_timestamp):
                self.data[update_timestamp] = []
            if vote not in self.data[update_timestamp]:
                self.data[update_timestamp].append(vote)

        while len(self.data) > self.cache_size:
            oldest_ts = min(self.data.keys())
            del self.data[oldest_ts]

    def rewards(self) -> list[list[RewardVote]]:
        rewards = list(self.data.values())
        rewards.sort(key=lambda item: item[0].body.update_timestamp)
        return rewards

    def clear(self) -> None:
        self.data = {}


async def process_rewards(protocol_config: ProtocolConfig) -> None:
    if not await keeper_contract.can_update_rewards():
        return

    votes = await _fetch_reward_votes(protocol_config.oracles)
    if not votes:
        logger.warning('No active votes')
        return

    current_nonce = await keeper_contract.get_rewards_nonce()
    votes = [vote for vote in votes if vote.nonce == current_nonce]

    if not votes:
        logger.info('No votes with nonce %d', current_nonce)
        return

    rewards_cache = RewardsCache.get_or_create(current_nonce)
    rewards_cache.update(votes)

    timestamp_votes, winner = _find_earliest_winner(
        cache=rewards_cache, rewards_threshold=protocol_config.rewards_threshold
    )
    if winner is None or timestamp_votes is None:
        logger.warning('Not enough oracle votes to update rewards, skipping update...')
        return

    logger.info(
        'Submitting rewards update: '
        'root=%s, ipfs hash=%s, timestamp=%d, avg_reward_per_second=%d',
        winner.root,
        winner.ipfs_hash,
        winner.update_timestamp,
        winner.avg_reward_per_second,
    )

    signatures_count = 0
    signatures = b''
    for vote in sorted(timestamp_votes, key=lambda x: Web3.to_int(hexstr=x.oracle_address)):
        if signatures_count >= protocol_config.rewards_threshold:
            break

        if vote.body == winner:
            signatures += vote.signature
            signatures_count += 1

    try:
        submitted = await _submit_vote(
            winner,
            signatures=signatures,
        )
    except ContractLogicError:
        # the contract rejected these votes, retrying them would revert again
        rewards_cache.clear()
        raise

    if submitted:
        rewards_cache.clear()


def _find_earliest_winner(
    cache: RewardsCache, rewards_threshold: int
) -> tuple[Iterable[RewardVote], RewardVoteBody] | tuple[None, None]:
    for timestamp_votes in cache.rewards():
        counter = Counter([vote.body for vote in timestamp_votes])
        winner, winner_vote_count = counter.most_common(1)[0]

        if not _can_submit(winner_vote_count, rewards_threshold):
            logger.warning(
                'Not enough oracle votes for timestamp %s, checking next timestamp...',
                winner.update_timestamp,
            )
            continue
        return timestamp_votes, winner

    return None, None


async def _fetch_reward_votes(oracles: list[Oracle]) -> list[RewardVote]:
    async with aiohttp.ClientSession() as session:
        results = await asyncio.gather(
            *[_fetch_vote_from_oracle(session=session, oracle=oracle) for oracle in oracles],
            return_exceptions=True,
        )

    votes: list[RewardVote] = []
    for result in results:
        if isinstance(result, Exception):
            logger.warning(result)
            continue
        if isinstance(result, BaseException):
            # Re-raise system-exiting exceptions
            raise result

        votes.append(result)

    return votes


def _can_submit(signatures_count: int, threshold: int) -> bool:
    return signatures_count >= threshold


async def _fetch_vote_from_oracle(session: ClientSession, oracle: Oracle) -> RewardVote:
    results = await asyncio.gather(
        *(_fetch_vote_from_endpoint(session, oracle, endpoint) for endpoint in oracle.endpoints),
        return_exceptions=True,
    )
    votes: list[RewardVote] = []
    for endpoint, result in zip(oracle.endpoints, results):
        if isinstance(result, Exception):
            logger.warning('%s from %s', repr(result), endpoint)
            continue
        if isinstance(result, BaseException):
            # Re-raise system-exiting exceptions
            raise result
        votes.append(result)

    if not votes:
        raise RuntimeError(f'All endpoints are unavailable for oracle {oracle.public_key}')

    max_nonce = max(v.nonce for v in votes)
    votes = [v for v in votes if v.nonce == max_nonce]
    if len(votes) == 1:
        return votes[0]

    votes.sort(key=lambda v: v.body.update_timestamp)

    return votes[-1]


async def _fetch_vote_from_endpoint(
    session: ClientSession, oracle: Oracle, endpoint: str
) -> RewardVote:
    url = urljoin(endpoint, REWARD_VOTE_URL_PATH)
    data = await aiohttp_fetch(session, url)

    if not data:
        logger.warning('Empty response from oracle')
        raise RuntimeError(f'Invalid response from endpoint {endpoint}')

    for key in [
        'nonce',
        'update_timestamp',
        'signature',
        'root',
        'ipfs_hash',
        'avg_reward_per_second',
    ]:
        if key not in data.keys():
            logger.warning('Invalid response from oracle')
            raise RuntimeError(f'Invalid response from endpoint {endpoint}')

    metrics.oracle_avg_rewards_per_second.labels(oracle_address=endpoint, network=NETWORK).set(
        data['avg_reward_per_second']
    )
    metrics.oracle_update_timestamp.labels(oracle_address=endpoint, network=NETWORK).set(
        data['update_timestamp']
    )

    vote = RewardVote(
        oracle_address=oracle.address,
        nonce=data['nonce'],
        signature=Web3.to_bytes(hexstr=data['signature']),
        body=RewardVoteBody(
            root=data['root'],
            ipfs_hash=data['ipfs_hash'],
            avg_reward_per_second=data['avg_reward_per_second'],
            update_timestamp=Timestamp(data['update_timestamp']),
        ),
    )
    return vote


async def _submit_vote(
    vote: RewardVoteBody,
    signatures: bytes,
) -> bool:
    tx_receipt = await keeper_contract.update_rewards(vote, signatures)

    if tx_receipt is None:
        logger.error('Rewards transaction failed')
        return False

    tx_hash = Web3.to_hex(tx_receipt['transactionHash'])
    logger.info('Rewards have been successfully updated. Tx hash: %s', tx_hash)
    return True
