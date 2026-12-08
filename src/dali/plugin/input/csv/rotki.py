# Copyright 2026 eprbell
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# pylint: disable=too-many-lines

# This plugin reads the history-events CSV exported by rotki
# (https://rotki.com, "Exporting History Events") and converts it to DaLI
# transactions.
#
# Rotki exports one row per event leg. A single transaction (a trade, an
# exchange transfer, a bridge, ...) is represented by several rows sharing the
# same group_identifier and ordered by sequence_index. The plugin groups the
# rows, classifies each group and emits InTransaction / OutTransaction /
# IntraTransaction objects.
#
# The CSV format is defined by rotki's serializer:
#   rotkehlchen/history/events/structures/base.py::serialize_for_csv
#   rotkehlchen/accounting/export/csv.py::dict_to_csv_file
#   rotkehlchen/api/services/history.py::export_history_events
#
# The columns are header-driven (never positional) because rotki adds
# entry-type-specific columns (tx_ref, counterparty, address,
# validator_index, ...) and optional notes columns.

import ast
import csv
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from datetime import timezone as datetime_timezone
from enum import Enum, auto
from typing import Any, Dict, List, Optional, Set, Tuple, cast

import pytz
from dateutil.parser import parse as parse_datetime
from pytz.exceptions import (
    AmbiguousTimeError,
    NonExistentTimeError,
    UnknownTimeZoneError,
)
from rp2.abstract_country import AbstractCountry
from rp2.logger import create_logger
from rp2.rp2_decimal import ZERO, RP2Decimal
from rp2.rp2_error import RP2RuntimeError

from dali.abstract_input_plugin import AbstractInputPlugin
from dali.abstract_transaction import AbstractTransaction
from dali.configuration import Keyword
from dali.in_transaction import InTransaction
from dali.intra_transaction import IntraTransaction
from dali.out_transaction import OutTransaction

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_PLUGIN_NAME: str = "Rotki_CSV"

_REQUIRED_HEADERS: Set[str] = {
    "timestamp",
    "event_type",
    "location",
    "asset",
    "amount",
    "entry_type",
    "group_identifier",
    "sequence_index",
}

# Timestamp formats tried when the user does not configure date_format. The
# first one is rotki's default (see DEFAULT_DATE_DISPLAY_FORMAT in rotki).
_NAIVE_DATE_FORMATS: Tuple[str, ...] = (
    "%d/%m/%Y %H:%M:%S",
    "%d/%m/%Y %H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%m/%d/%Y %H:%M:%S",
)

_TIMEZONE_TOKEN_REGEX = re.compile(r"^[A-Za-z]{2,6}$")
_NUMERIC_TIMEZONE_REGEX = re.compile(r"^([+-])(\d{2}):?(\d{2})$")

# Rotki's Bitcoin decoder describes a transfer between two tracked addresses as
# "Transfer <amount> <asset> to <address>". The CSV leaves the address column
# empty for Bitcoin events, so the auto-generated note is the only source for
# the destination.
_TRANSFER_NOTE_REGEX = re.compile(r"^Transfer\s+\S+\s+\S+\s+to\s+(?P<address>\S+)\s*$")

# A broad list of ISO 4217 codes. Rotki's main currency (and therefore the
# fiat_value column) is always one of these. Stablecoins are deliberately not
# included: they are crypto assets for RP2.
_FIAT_CODES: Set[str] = {
    "AED",
    "AFN",
    "ALL",
    "AMD",
    "ANG",
    "AOA",
    "ARS",
    "AUD",
    "AWG",
    "AZN",
    "BAM",
    "BBD",
    "BDT",
    "BGN",
    "BHD",
    "BIF",
    "BMD",
    "BND",
    "BOB",
    "BRL",
    "BSD",
    "BTN",
    "BWP",
    "BYN",
    "BZD",
    "CAD",
    "CDF",
    "CHF",
    "CLP",
    "CNY",
    "COP",
    "CRC",
    "CUP",
    "CVE",
    "CZK",
    "DJF",
    "DKK",
    "DOP",
    "DZD",
    "EGP",
    "ERN",
    "ETB",
    "EUR",
    "FJD",
    "FKP",
    "GBP",
    "GEL",
    "GHS",
    "GIP",
    "GMD",
    "GNF",
    "GTQ",
    "GYD",
    "HKD",
    "HNL",
    "HTG",
    "HUF",
    "IDR",
    "ILS",
    "INR",
    "IQD",
    "IRR",
    "ISK",
    "JMD",
    "JOD",
    "JPY",
    "KES",
    "KGS",
    "KHR",
    "KMF",
    "KPW",
    "KRW",
    "KWD",
    "KYD",
    "KZT",
    "LAK",
    "LBP",
    "LKR",
    "LRD",
    "LSL",
    "LYD",
    "MAD",
    "MDL",
    "MGA",
    "MKD",
    "MMK",
    "MNT",
    "MOP",
    "MRU",
    "MUR",
    "MVR",
    "MWK",
    "MXN",
    "MYR",
    "MZN",
    "NAD",
    "NGN",
    "NIO",
    "NOK",
    "NPR",
    "NZD",
    "OMR",
    "PAB",
    "PEN",
    "PGK",
    "PHP",
    "PKR",
    "PLN",
    "PYG",
    "QAR",
    "RON",
    "RSD",
    "RUB",
    "RWF",
    "SAR",
    "SBD",
    "SCR",
    "SDG",
    "SEK",
    "SGD",
    "SHP",
    "SLE",
    "SOS",
    "SRD",
    "SSP",
    "STN",
    "SVC",
    "SYP",
    "SZL",
    "THB",
    "TJS",
    "TMT",
    "TND",
    "TOP",
    "TRY",
    "TTD",
    "TWD",
    "TZS",
    "UAH",
    "UGX",
    "USD",
    "UYU",
    "UZS",
    "VES",
    "VND",
    "VUV",
    "WST",
    "XAF",
    "XCD",
    "XOF",
    "XPF",
    "YER",
    "ZAR",
    "ZMW",
    "ZWL",
}

# Rotki location identifiers for centralized exchanges. Only used to produce
# friendly account names and to recognize exchange-side movements.
_KNOWN_CEX: Dict[str, str] = {
    "binance": "Binance",
    "binanceus": "Binance US",
    "binance_us": "Binance US",
    "bitcoin.de": "Bitcoin.de",
    "bitfinex": "Bitfinex",
    "bitget": "Bitget",
    "bitmex": "BitMEX",
    "bitpanda": "Bitpanda",
    "bitstamp": "Bitstamp",
    "bittrex": "Bittrex",
    "blockfi": "BlockFi",
    "bybit": "Bybit",
    "coinbase": "Coinbase",
    "coinbaseprime": "Coinbase Prime",
    "coinbasepro": "Coinbase Pro",
    "cryptocom": "Crypto.com",
    "deribit": "Deribit",
    "ftx": "FTX",
    "ftxus": "FTX US",
    "gate": "Gate.io",
    "gemini": "Gemini",
    "htx": "HTX",
    "huobi": "Huobi",
    "iconomi": "Iconomi",
    "independentreserve": "Independent Reserve",
    "kraken": "Kraken",
    "kucoin": "KuCoin",
    "liquid": "Liquid",
    "mexc": "MEXC",
    "nexo": "Nexo",
    "okx": "OKX",
    "pionex": "Pionex",
    "poloniex": "Poloniex",
    "shapeshift": "ShapeShift",
    "uphold": "Uphold",
    "wazirx": "WazirX",
    "woo": "WOO X",
}

# ---------------------------------------------------------------------------
# Rotki event categories
# ---------------------------------------------------------------------------


class _Category(Enum):
    """Direction-aware semantic category derived from (event_type, event_subtype)."""

    # Outgoing (crypto leaves the account)
    TRADE_OUT = auto()
    SEND = auto()
    PAYMENT_OUT = auto()
    DONATE = auto()
    LOSS = auto()
    HACK_LOSS = auto()
    CLAWBACK = auto()
    BURN = auto()
    LIQUIDATION_LOSS = auto()
    LP_LOSS = auto()
    NFT_BURN = auto()
    MIGRATE_OUT = auto()
    PROTOCOL_DEPOSIT = auto()
    STAKE_DEPOSIT = auto()
    REPAY = auto()
    BRIDGE_OUT = auto()
    ACCOUNT_WITHDRAWAL = auto()

    # Incoming (crypto enters the account)
    TRADE_IN = auto()
    RECEIVE = auto()
    PAYMENT_IN = auto()
    RECEIVE_DONATION = auto()
    AIRDROP = auto()
    INCOME = auto()
    INTEREST = auto()
    REWARD = auto()
    STAKING_REWARD = auto()
    CASHBACK = auto()
    REFUND = auto()
    GRANT = auto()
    PROFIT = auto()
    NFT_MINT = auto()
    MIGRATE_IN = auto()
    PROTOCOL_WITHDRAWAL = auto()
    UNSTAKE = auto()
    BORROW = auto()
    BRIDGE_IN = auto()
    ACCOUNT_DEPOSIT = auto()

    # Fees and neutral events
    FEE = auto()
    SELF_TRANSFER = auto()
    INFORMATIONAL = auto()
    UNKNOWN = auto()


# This table mirrors rotki's EVENT_CATEGORY_MAPPINGS
# (rotkehlchen/accounting/constants.py), collapsed to the categories DaLI needs.
_CATEGORY_MAP: Dict[Tuple[str, str], _Category] = {
    # INFORMATIONAL
    ("informational", "none"): _Category.INFORMATIONAL,
    ("informational", "governance"): _Category.INFORMATIONAL,
    ("informational", "deposit asset"): _Category.INFORMATIONAL,
    ("informational", "remove asset"): _Category.PROTOCOL_WITHDRAWAL,
    ("informational", "place order"): _Category.INFORMATIONAL,
    ("informational", "create"): _Category.INFORMATIONAL,
    ("informational", "update"): _Category.INFORMATIONAL,
    ("informational", "apply"): _Category.INFORMATIONAL,
    ("informational", "approve"): _Category.INFORMATIONAL,
    ("informational", "attest"): _Category.INFORMATIONAL,
    ("informational", "mev reward"): _Category.INCOME,
    ("informational", "block production"): _Category.INCOME,
    ("informational", "consolidate"): _Category.INFORMATIONAL,
    ("informational", "delegate"): _Category.INFORMATIONAL,
    ("informational", "message"): _Category.INFORMATIONAL,
    # RECEIVE
    ("receive", "reward"): _Category.REWARD,
    ("receive", "receive wrapped"): _Category.RECEIVE,
    ("receive", "generate debt"): _Category.BORROW,
    ("receive", "return wrapped"): _Category.RECEIVE,
    ("receive", "airdrop"): _Category.AIRDROP,
    ("receive", "donate"): _Category.RECEIVE_DONATION,
    ("receive", "none"): _Category.RECEIVE,
    ("receive", "liquidate"): _Category.INCOME,
    ("receive", "payment"): _Category.PAYMENT_IN,
    ("receive", "grant"): _Category.GRANT,
    ("receive", "interest"): _Category.INTEREST,
    ("receive", "cashback"): _Category.CASHBACK,
    ("receive", "refund"): _Category.REFUND,
    ("receive", "spam"): _Category.INFORMATIONAL,
    ("receive", "bridge"): _Category.BRIDGE_IN,
    # DEPOSIT
    ("deposit", "deposit asset"): _Category.ACCOUNT_DEPOSIT,
    ("deposit", "deposit for wrapped"): _Category.PROTOCOL_DEPOSIT,
    ("deposit", "deposit to protocol"): _Category.PROTOCOL_DEPOSIT,
    ("deposit", "bridge"): _Category.BRIDGE_OUT,
    ("deposit", "place order"): _Category.INFORMATIONAL,
    ("deposit", "fee"): _Category.FEE,
    # SPEND
    ("spend", "return wrapped"): _Category.SEND,
    ("spend", "payback debt"): _Category.REPAY,
    ("spend", "fee"): _Category.FEE,
    ("spend", "donate"): _Category.DONATE,
    ("spend", "payment"): _Category.PAYMENT_OUT,
    ("spend", "interest payment"): _Category.PAYMENT_OUT,
    ("spend", "none"): _Category.SEND,
    ("spend", "clawback"): _Category.CLAWBACK,
    ("spend", "burn"): _Category.BURN,
    ("spend", "refund"): _Category.REFUND,
    ("spend", "bridge"): _Category.BRIDGE_OUT,
    # LOSS
    ("loss", "liquidate"): _Category.LIQUIDATION_LOSS,
    ("loss", "hack"): _Category.HACK_LOSS,
    ("loss", "liquidity provision loss"): _Category.LP_LOSS,
    ("loss", "none"): _Category.LOSS,
    # WITHDRAWAL
    ("withdrawal", "remove asset"): _Category.ACCOUNT_WITHDRAWAL,
    ("withdrawal", "redeem wrapped"): _Category.RECEIVE,
    ("withdrawal", "withdraw from protocol"): _Category.PROTOCOL_WITHDRAWAL,
    ("withdrawal", "bridge"): _Category.BRIDGE_IN,
    ("withdrawal", "cancel order"): _Category.REFUND,
    ("withdrawal", "refund"): _Category.REFUND,
    ("withdrawal", "generate debt"): _Category.BORROW,
    ("withdrawal", "fee"): _Category.FEE,
    # TRADE
    ("trade", "spend"): _Category.TRADE_OUT,
    ("trade", "receive"): _Category.TRADE_IN,
    ("trade", "none"): _Category.INFORMATIONAL,
    ("trade", "fee"): _Category.FEE,
    # RENEW
    ("renew", "none"): _Category.SEND,
    # STAKING
    ("staking", "deposit asset"): _Category.STAKE_DEPOSIT,
    ("staking", "deposit for wrapped"): _Category.STAKE_DEPOSIT,
    ("staking", "reward"): _Category.STAKING_REWARD,
    ("staking", "remove asset"): _Category.UNSTAKE,
    ("staking", "redeem wrapped"): _Category.UNSTAKE,
    ("staking", "block production"): _Category.STAKING_REWARD,
    ("staking", "mev reward"): _Category.INCOME,
    ("staking", "fee"): _Category.FEE,
    # TRANSFER
    ("transfer", "donate"): _Category.DONATE,
    ("transfer", "none"): _Category.SELF_TRANSFER,
    ("transfer", "fee"): _Category.FEE,
    # ADJUSTMENT
    ("adjustment", "spend"): _Category.SEND,
    ("adjustment", "receive"): _Category.RECEIVE,
    # DEPLOY
    ("deploy", "none"): _Category.INFORMATIONAL,
    ("deploy", "spend"): _Category.SEND,
    ("deploy", "nft"): _Category.NFT_MINT,
    ("deploy", "fee"): _Category.FEE,
    # MIGRATE
    ("migrate", "spend"): _Category.MIGRATE_OUT,
    ("migrate", "receive"): _Category.MIGRATE_IN,
    # FAIL
    ("fail", "fee"): _Category.FEE,
    # MINT
    ("mint", "nft"): _Category.NFT_MINT,
    ("mint", "fee"): _Category.FEE,
    # BURN
    ("burn", "nft"): _Category.NFT_BURN,
    # MULTI TRADE
    ("multi trade", "spend"): _Category.TRADE_OUT,
    ("multi trade", "receive"): _Category.TRADE_IN,
    ("multi trade", "fee"): _Category.FEE,
    # MARGIN
    ("margin", "profit"): _Category.PROFIT,
    ("margin", "loss"): _Category.LOSS,
    ("margin", "fee"): _Category.FEE,
    # TRANSACTION TO SELF
    ("transaction to self", "none"): _Category.SELF_TRANSFER,
    # EXCHANGE ADJUSTMENT
    ("exchange adjustment", "spend"): _Category.SEND,
    ("exchange adjustment", "receive"): _Category.RECEIVE,
    # EXCHANGE TRANSFER
    ("exchange transfer", "spend"): _Category.ACCOUNT_WITHDRAWAL,
    ("exchange transfer", "receive"): _Category.ACCOUNT_DEPOSIT,
    ("exchange transfer", "fee"): _Category.FEE,
}

_OUT_CATEGORIES: Set[_Category] = {
    _Category.TRADE_OUT,
    _Category.SEND,
    _Category.PAYMENT_OUT,
    _Category.DONATE,
    _Category.LOSS,
    _Category.HACK_LOSS,
    _Category.CLAWBACK,
    _Category.BURN,
    _Category.LIQUIDATION_LOSS,
    _Category.LP_LOSS,
    _Category.NFT_BURN,
    _Category.MIGRATE_OUT,
    _Category.PROTOCOL_DEPOSIT,
    _Category.STAKE_DEPOSIT,
    _Category.REPAY,
    _Category.BRIDGE_OUT,
    _Category.ACCOUNT_WITHDRAWAL,
    _Category.FEE,
}

_IN_CATEGORIES: Set[_Category] = {
    _Category.TRADE_IN,
    _Category.RECEIVE,
    _Category.PAYMENT_IN,
    _Category.RECEIVE_DONATION,
    _Category.AIRDROP,
    _Category.INCOME,
    _Category.INTEREST,
    _Category.REWARD,
    _Category.STAKING_REWARD,
    _Category.CASHBACK,
    _Category.REFUND,
    _Category.GRANT,
    _Category.PROFIT,
    _Category.NFT_MINT,
    _Category.MIGRATE_IN,
    _Category.PROTOCOL_WITHDRAWAL,
    _Category.UNSTAKE,
    _Category.BORROW,
    _Category.BRIDGE_IN,
    _Category.ACCOUNT_DEPOSIT,
}

# Categories whose two legs can legitimately appear in one group and represent
# a single move (e.g. an exchange transfer or a bridge with both sides).
_MOVEMENT_PAIR_CATEGORIES: Set[_Category] = {
    _Category.ACCOUNT_WITHDRAWAL,
    _Category.ACCOUNT_DEPOSIT,
    _Category.BRIDGE_OUT,
    _Category.BRIDGE_IN,
    _Category.MIGRATE_OUT,
    _Category.MIGRATE_IN,
}

_OUT_TRANSACTION_TYPE: Dict[_Category, str] = {
    _Category.TRADE_OUT: Keyword.SELL.value,
    _Category.SEND: Keyword.SELL.value,
    _Category.PAYMENT_OUT: Keyword.SELL.value,
    _Category.DONATE: Keyword.DONATE.value,
    _Category.LOSS: Keyword.LOST.value,
    _Category.HACK_LOSS: Keyword.LOST.value,
    _Category.CLAWBACK: Keyword.LOST.value,
    _Category.BURN: Keyword.LOST.value,
    _Category.LIQUIDATION_LOSS: Keyword.LOST.value,
    _Category.LP_LOSS: Keyword.LOST.value,
    _Category.NFT_BURN: Keyword.LOST.value,
    _Category.REPAY: Keyword.SELL.value,
}

_IN_TRANSACTION_TYPE: Dict[_Category, str] = {
    _Category.TRADE_IN: Keyword.BUY.value,
    _Category.RECEIVE: Keyword.INCOME.value,
    _Category.PAYMENT_IN: Keyword.INCOME.value,
    _Category.RECEIVE_DONATION: Keyword.GIFT.value,
    _Category.AIRDROP: Keyword.AIRDROP.value,
    _Category.INCOME: Keyword.INCOME.value,
    _Category.INTEREST: Keyword.INTEREST.value,
    _Category.REWARD: Keyword.INCOME.value,
    _Category.STAKING_REWARD: Keyword.STAKING.value,
    _Category.CASHBACK: Keyword.INCOME.value,
    _Category.REFUND: Keyword.INCOME.value,
    _Category.GRANT: Keyword.INCOME.value,
    _Category.PROFIT: Keyword.INCOME.value,
    _Category.NFT_MINT: Keyword.BUY.value,
    _Category.BORROW: Keyword.BUY.value,
}

# Categories that are modeled as a move to/from a synthetic account because
# RP2 cannot represent the protocol/debt itself.
_SYNTHETIC_PREFIX: Dict[_Category, str] = {
    _Category.PROTOCOL_DEPOSIT: "Protocol",
    _Category.PROTOCOL_WITHDRAWAL: "Protocol",
    _Category.STAKE_DEPOSIT: "Staking",
    _Category.UNSTAKE: "Staking",
    _Category.BRIDGE_OUT: "Bridge",
    _Category.BRIDGE_IN: "Bridge",
    _Category.MIGRATE_OUT: "Migration",
    _Category.MIGRATE_IN: "Migration",
}

# DeFi categories that can be skipped as a whole group when defi_mode=skip.
_DEFI_CATEGORIES: Set[_Category] = {
    _Category.PROTOCOL_DEPOSIT,
    _Category.PROTOCOL_WITHDRAWAL,
    _Category.STAKE_DEPOSIT,
    _Category.UNSTAKE,
    _Category.BORROW,
    _Category.REPAY,
    _Category.BRIDGE_OUT,
    _Category.BRIDGE_IN,
    _Category.MIGRATE_OUT,
    _Category.MIGRATE_IN,
}

_PENDING_KIND_CEX: str = "cex"
_PENDING_KIND_PLAIN: str = "plain"
_PENDING_KIND_BRIDGE: str = "bridge"
_PENDING_KIND_MIGRATE: str = "migrate"

_DIRECTION_OUT: str = "out"
_DIRECTION_IN: str = "in"


# ---------------------------------------------------------------------------
# Internal data structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _RotkiEvent:
    timestamp: datetime
    event_type: str
    event_subtype: str
    location: str
    location_path: str
    location_label: str
    asset: str
    asset_symbol: str
    amount: RP2Decimal
    fiat_value: RP2Decimal
    identifier: str
    entry_type: str
    group_identifier: str
    sequence_index: int
    direction: str
    extra_data: Dict[str, Any]
    auto_notes: Optional[str]
    user_notes: Optional[str]
    tx_ref: Optional[str]
    counterparty: Optional[str]
    address: Optional[str]
    raw_data: str

    @property
    def notes(self) -> Optional[str]:
        if self.user_notes:
            return self.user_notes
        if self.auto_notes:
            return self.auto_notes
        return None


@dataclass(frozen=True)
class _PendingIntra:
    kind: str
    direction: str
    event: _RotkiEvent
    asset: str
    amount: RP2Decimal
    fee: RP2Decimal
    exchange: str
    location: str
    holder: str
    spot_price: str
    notes: Optional[str]

    @property
    def timestamp(self) -> datetime:
        return self.event.timestamp

    @property
    def tx_hash(self) -> Optional[str]:
        for value in (
            self.event.tx_ref,
            self.event.extra_data.get("transaction_id"),
            self.event.extra_data.get("reference"),
        ):
            if value:
                return str(value).lower()
        return None

    @property
    def address(self) -> Optional[str]:
        value = self.event.address or self.event.extra_data.get("address")
        return str(value).lower() if value else None


@dataclass(frozen=True)
class _ReportEntry:
    timestamp: str
    group: str
    event_type: str
    event_subtype: str
    asset: str
    amount: str
    reason: str


@dataclass
class _RunContext:
    result: List[AbstractTransaction] = field(default_factory=list)
    pending: List[_PendingIntra] = field(default_factory=list)
    synthetic_funded: Set[Tuple[str, str]] = field(default_factory=set)
    report: List[_ReportEntry] = field(default_factory=list)
    rows: int = 0
    groups: int = 0
    in_count: int = 0
    out_count: int = 0
    intra_count: int = 0
    skipped: int = 0
    unknown: int = 0


# ---------------------------------------------------------------------------
# Plugin
# ---------------------------------------------------------------------------


class InputPlugin(AbstractInputPlugin):
    def __init__(
        self,
        account_holder: str,
        csv_file: str,
        native_fiat: Optional[str] = None,
        delimiter: Optional[str] = None,
        date_format: Optional[str] = None,
        timezone: Optional[str] = None,
        fiat_currency: Optional[str] = None,
        asset_map_file: Optional[str] = None,
        defi_mode: Optional[str] = None,
        on_unknown: Optional[str] = None,
        report_file: Optional[str] = None,
        pairing_window_hours: Optional[int] = None,
    ) -> None:
        super().__init__(account_holder=account_holder, native_fiat=native_fiat)

        self.__csv_file: str = csv_file
        self.__delimiter: str = delimiter if delimiter is not None else ","
        if len(self.__delimiter) != 1:
            raise RP2RuntimeError(f"delimiter must be a single character, got '{self.__delimiter}'")

        self.__date_format: Optional[str] = date_format
        self.__timezone_name: Optional[str] = timezone
        if timezone is not None:
            try:
                pytz.timezone(timezone)
            except UnknownTimeZoneError as exc:
                raise RP2RuntimeError(f"Unknown timezone '{timezone}' in rotki plugin configuration") from exc

        self.__fiat_currency: Optional[str] = fiat_currency.upper() if fiat_currency else None
        self.__asset_map: Dict[str, str] = self._load_mapping(asset_map_file, "asset map")

        self.__defi_mode: str = (defi_mode or "synthetic").lower()
        if self.__defi_mode not in {"synthetic", "skip"}:
            raise RP2RuntimeError(f"defi_mode must be 'synthetic' or 'skip', got '{self.__defi_mode}'")

        self.__on_unknown: str = (on_unknown or "warn").lower()
        if self.__on_unknown not in {"warn", "error", "skip"}:
            raise RP2RuntimeError(f"on_unknown must be 'warn', 'error' or 'skip', got '{self.__on_unknown}'")

        self.__report_file: Optional[str] = report_file
        self.__pairing_window: timedelta = timedelta(hours=pairing_window_hours if pairing_window_hours is not None else 48)
        if self.__pairing_window.total_seconds() <= 0:
            raise RP2RuntimeError("pairing_window_hours must be positive")

        self.__logger = create_logger(f"{_PLUGIN_NAME}/{self.account_holder}")

    # ------------------------------------------------------------------
    # AbstractInputPlugin
    # ------------------------------------------------------------------

    def load(self, country: AbstractCountry) -> List[AbstractTransaction]:
        events: List[_RotkiEvent] = self._read_events(self.__csv_file)
        context = _RunContext(rows=len(events))
        if not events:
            self.__logger.warning("No rotki events found in %s", self.__csv_file)
            return context.result

        self._infer_fiat_currency(events)
        groups: List[List[_RotkiEvent]] = self._group_events(events)
        for group in groups:
            self._process_group(group, context)

        self._resolve_pending(context)
        self._write_report(context)
        context.result.sort(key=lambda transaction: parse_datetime(transaction.timestamp))

        self.__logger.info(
            "Rotki CSV: %d rows in %d groups -> %d IN, %d OUT, %d INTRA, %d skipped, %d unknown, %d flagged",
            context.rows,
            context.groups,
            context.in_count,
            context.out_count,
            context.intra_count,
            context.skipped,
            context.unknown,
            len(context.report),
        )
        return context.result

    # ------------------------------------------------------------------
    # CSV reading and normalization
    # ------------------------------------------------------------------

    def _read_events(self, file_path: str) -> List[_RotkiEvent]:
        result: List[_RotkiEvent] = []
        try:
            with open(file_path, encoding="utf-8-sig", newline="") as csv_file:
                reader = csv.reader(csv_file, delimiter=self.__delimiter)
                try:
                    raw_header = next(reader)
                except StopIteration:
                    return result
                header: List[str] = [cell.strip() for cell in raw_header]
                missing_headers: Set[str] = _REQUIRED_HEADERS - set(header)
                if missing_headers:
                    raise RP2RuntimeError(
                        f"Rotki CSV '{file_path}' is missing required column(s): {', '.join(sorted(missing_headers))}. " f"Found columns: {', '.join(header)}"
                    )
                self.__logger.debug("Header: %s", header)

                for row_number, row in enumerate(reader, start=2):
                    if not row or all(not cell.strip() for cell in row):
                        continue
                    if len(row) < len(header):
                        row = row + [""] * (len(header) - len(row))
                    values: Dict[str, str] = dict(zip(header, row))
                    if not values.get("timestamp", "").strip() and not values.get("event_type", "").strip():
                        continue
                    raw_data: str = self.__delimiter.join(row).strip() or f"rotki row {row_number}"
                    try:
                        result.append(self._normalize_event(values, raw_data, row_number))
                    except (RP2RuntimeError, ValueError) as exc:
                        self.__logger.warning("Skipping rotki CSV row %d (%s): %s", row_number, raw_data, exc)
        except OSError as exc:
            raise RP2RuntimeError(f"Could not read rotki CSV '{file_path}': {exc}") from exc

        return result

    def _normalize_event(self, values: Dict[str, str], raw_data: str, row_number: int) -> _RotkiEvent:
        timestamp: datetime = self._parse_timestamp(values["timestamp"].strip())
        event_type: str = values.get("event_type", "").strip().lower()
        event_subtype: str = values.get("event_subtype", "").strip().lower() or "none"
        asset: str = values.get("asset", "").strip()
        asset_symbol: str = values.get("asset_symbol", "").strip() or asset
        if not asset:
            raise RP2RuntimeError("missing asset")
        amount: RP2Decimal = self._to_decimal(values.get("amount"))
        fiat_value: RP2Decimal = self._to_decimal(values.get("fiat_value"))
        group_identifier: str = values.get("group_identifier", "").strip() or f"__rotki_row_{row_number}"
        sequence_index: int = self._to_int(values.get("sequence_index"))
        extra_data: Dict[str, Any] = self._parse_extra_data(values.get("extra_data"))

        return _RotkiEvent(
            timestamp=timestamp,
            event_type=event_type,
            event_subtype=event_subtype,
            location=values.get("location", "").strip(),
            location_path=values.get("location_path", "").strip(),
            location_label=values.get("location_label", "").strip(),
            asset=asset,
            asset_symbol=asset_symbol,
            amount=amount,
            fiat_value=fiat_value,
            identifier=values.get("identifier", "").strip(),
            entry_type=values.get("entry_type", "").strip().lower(),
            group_identifier=group_identifier,
            sequence_index=sequence_index,
            direction=values.get("direction", "").strip().lower(),
            extra_data=extra_data,
            auto_notes=values.get("auto_notes", "").strip() or None,
            user_notes=values.get("user_notes", "").strip() or None,
            tx_ref=values.get("tx_ref", "").strip() or None,
            counterparty=values.get("counterparty", "").strip() or None,
            address=values.get("address", "").strip() or None,
            raw_data=raw_data,
        )

    @staticmethod
    def _to_decimal(value: Optional[str]) -> RP2Decimal:
        if value is None:
            return ZERO
        text: str = value.strip()
        if not text:
            return ZERO
        try:
            return RP2Decimal(text)
        except ValueError as exc:
            raise RP2RuntimeError(f"invalid decimal '{text}'") from exc

    @staticmethod
    def _to_int(value: Optional[str]) -> int:
        if value is None:
            return 0
        text: str = value.strip()
        if not text:
            return 0
        try:
            return int(float(text))
        except ValueError as exc:
            raise RP2RuntimeError(f"invalid integer '{text}'") from exc

    @staticmethod
    def _parse_extra_data(value: Optional[str]) -> Dict[str, Any]:
        if value is None:
            return {}
        text: str = value.strip()
        if not text or text.lower() in {"none", "null"}:
            return {}
        parsed: Any
        try:
            parsed = ast.literal_eval(text)
        except (ValueError, SyntaxError):
            try:
                parsed = json.loads(text)
            except (ValueError, TypeError):
                return {}
        return parsed if isinstance(parsed, dict) else {}

    @staticmethod
    def _load_mapping(path: Optional[str], description: str) -> Dict[str, str]:
        if path is None:
            return {}
        try:
            with open(path, encoding="utf-8") as mapping_file:
                data: Any = json.load(mapping_file)
        except (OSError, ValueError) as exc:
            raise RP2RuntimeError(f"Could not read {description} file '{path}': {exc}") from exc
        if not isinstance(data, dict):
            raise RP2RuntimeError(f"{description} file '{path}' must contain a JSON object")
        result: Dict[str, str] = {}
        for key, value in data.items():
            if not isinstance(value, str):
                raise RP2RuntimeError(f"{description} file '{path}' has a non-string value for key '{key}'")
            result[str(key)] = value
        return result

    # ------------------------------------------------------------------
    # Timestamp handling
    # ------------------------------------------------------------------

    def _parse_timestamp(self, value: str) -> datetime:
        if not value:
            raise RP2RuntimeError("empty timestamp")

        # ISO 8601 with an explicit offset (including a trailing Z).
        iso_value: str = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
        try:
            parsed: datetime = datetime.fromisoformat(iso_value)
            if parsed.tzinfo is not None:
                return parsed
        except ValueError:
            pass

        # User-configured format first.
        if self.__date_format is not None:
            try:
                return self._localize(datetime.strptime(value, self.__date_format), value)
            except ValueError:
                pass

        # Rotki's default format and a few common variants. The timezone token
        # is split off so that %Z (which is platform-dependent) is not needed.
        naive_value, token = self._split_timezone_token(value)
        for date_format in _NAIVE_DATE_FORMATS:
            try:
                return self._localize(datetime.strptime(naive_value, date_format), value, token)
            except ValueError:
                continue

        # Last resort: dateutil. It handles many formats, but for ambiguous
        # slash dates it defaults to month-first, hence the ordered formats above.
        try:
            parsed = parse_datetime(value)
        except (ValueError, OverflowError) as exc:
            raise RP2RuntimeError(f"could not parse timestamp '{value}': {exc}") from exc
        if parsed.tzinfo is None:
            return self._localize(parsed, value, token)
        if self.__timezone_name is not None:
            # Re-interpret the wall-clock time in the configured timezone.
            return self._localize(parsed.replace(tzinfo=None), value, token)
        return parsed

    @staticmethod
    def _split_timezone_token(value: str) -> Tuple[str, Optional[str]]:
        parts: List[str] = value.split()
        if len(parts) < 2:
            return value, None
        token: str = parts[-1]
        if _TIMEZONE_TOKEN_REGEX.match(token) or _NUMERIC_TIMEZONE_REGEX.match(token) or token.upper() == "Z":
            return " ".join(parts[:-1]), token
        return value, None

    def _localize(self, value: datetime, raw: str, token: Optional[str] = None) -> datetime:
        if value.tzinfo is not None:
            return value
        if token is None:
            _, token = self._split_timezone_token(raw)
        if token is not None:
            upper_token: str = token.upper()
            if upper_token in {"Z", "UTC", "GMT"}:
                return value.replace(tzinfo=datetime_timezone.utc)
            numeric_match = _NUMERIC_TIMEZONE_REGEX.match(token)
            if numeric_match:
                sign: int = 1 if numeric_match.group(1) == "+" else -1
                offset = datetime_timezone(sign * timedelta(hours=int(numeric_match.group(2)), minutes=int(numeric_match.group(3))))
                return value.replace(tzinfo=offset)
        if self.__timezone_name is not None:
            return self._localize_with_zone(value, token)
        # Rotki exports local time by default. Without a configured timezone we
        # can only use this machine's local timezone.
        self.__logger.warning(
            "Timestamp '%s' has no numeric UTC offset and no 'timezone' was configured: "
            "interpreting it in this machine's local timezone. Set 'timezone' to the timezone used by rotki.",
            raw,
        )
        return value.astimezone()

    def _localize_with_zone(self, value: datetime, token: Optional[str]) -> datetime:
        if self.__timezone_name is None:
            return value
        zone = pytz.timezone(self.__timezone_name)
        localize = getattr(zone, "localize")
        if token is not None:
            for is_dst in (True, False):
                candidate: datetime = cast(datetime, localize(value, is_dst=is_dst))
                candidate_tzname: Optional[str] = candidate.tzname()
                if candidate_tzname is not None and candidate_tzname.upper() == token.upper():
                    return candidate
        try:
            return cast(datetime, localize(value, is_dst=None))
        except (AmbiguousTimeError, NonExistentTimeError):
            return cast(datetime, localize(value, is_dst=True))

    # ------------------------------------------------------------------
    # Asset / account / fiat resolution
    # ------------------------------------------------------------------

    def _resolve_asset(self, event: _RotkiEvent) -> str:
        for key in (event.asset, event.asset_symbol):
            if key and key in self.__asset_map:
                return self.__asset_map[key]
        if event.asset_symbol:
            return event.asset_symbol
        if event.asset:
            return event.asset
        raise RP2RuntimeError(f"Could not resolve asset for rotki event: {event.raw_data}")

    def _resolve_exchange(self, event: _RotkiEvent) -> str:
        if event.location_label:
            return event.location_label
        if event.location:
            return event.location
        return "Rotki"

    def _is_fiat(self, event: _RotkiEvent) -> bool:
        symbol: str = (event.asset_symbol or event.asset).upper()
        if symbol in _FIAT_CODES:
            return True
        if self.__fiat_currency is not None and symbol == self.__fiat_currency:
            return True
        return self.native_fiat is not None and symbol == self.native_fiat.upper()

    def _is_cex_location(self, event: _RotkiEvent) -> bool:
        return event.entry_type == "asset movement event" or event.location.lower() in _KNOWN_CEX

    def _infer_fiat_currency(self, events: List[_RotkiEvent]) -> None:
        if self.__fiat_currency is not None:
            return
        # Prefer the fiat leg of trades: it is the most reliable indicator of
        # the export's main currency. Fall back to any fiat-denominated event.
        for trade_only in (True, False):
            counts: Dict[str, int] = {}
            for event in events:
                if trade_only and event.event_type not in {"trade", "multi trade"}:
                    continue
                symbol: str = (event.asset_symbol or event.asset).upper()
                if symbol in _FIAT_CODES:
                    counts[symbol] = counts.get(symbol, 0) + 1
            if counts:
                self.__fiat_currency = max(counts.items(), key=lambda item: item[1])[0]
                self.__logger.info("Detected rotki fiat currency '%s' from the CSV", self.__fiat_currency)
                return
        if self.native_fiat is not None:
            self.__fiat_currency = self.native_fiat.upper()

    def _fiat_ticker(self) -> Optional[str]:
        if self.__fiat_currency is None:
            return None
        if self.native_fiat is not None and self.__fiat_currency == self.native_fiat.upper():
            return None
        return self.__fiat_currency

    # ------------------------------------------------------------------
    # Grouping and classification
    # ------------------------------------------------------------------

    @staticmethod
    def _group_events(events: List[_RotkiEvent]) -> List[List[_RotkiEvent]]:
        groups: Dict[str, List[_RotkiEvent]] = {}
        for event in events:
            groups.setdefault(event.group_identifier, []).append(event)
        result: List[List[_RotkiEvent]] = []
        for group in groups.values():
            group.sort(key=lambda item: (item.sequence_index, item.timestamp))
            result.append(group)
        result.sort(key=lambda group: (group[0].timestamp, group[0].group_identifier))
        return result

    @staticmethod
    def _category(event: _RotkiEvent) -> _Category:
        return _CATEGORY_MAP.get((event.event_type, event.event_subtype), _Category.UNKNOWN)

    def _notes(self, event: _RotkiEvent, suffix: Optional[str] = None) -> Optional[str]:
        parts: List[str] = []
        if event.notes:
            parts.append(event.notes)
        if event.counterparty:
            parts.append(f"counterparty={event.counterparty}")
        if event.tx_ref:
            parts.append(f"tx={event.tx_ref}")
        if suffix:
            parts.append(suffix)
        return "; ".join(parts) if parts else None

    # ------------------------------------------------------------------
    # Group processing
    # ------------------------------------------------------------------

    def _process_group(self, group: List[_RotkiEvent], context: _RunContext) -> None:  # pylint: disable=too-many-return-statements
        context.groups += 1

        fee_events: List[_RotkiEvent] = [event for event in group if self._category(event) == _Category.FEE]
        main_events: List[_RotkiEvent] = [event for event in group if self._category(event) != _Category.FEE]

        if any(event.event_type == "exchange transfer" for event in group):
            self._process_exchange_transfer(group, fee_events, context)
            return

        if any(event.event_type in {"trade", "multi trade"} for event in group):
            trade_out: List[_RotkiEvent] = [event for event in group if self._category(event) == _Category.TRADE_OUT]
            trade_in: List[_RotkiEvent] = [event for event in group if self._category(event) == _Category.TRADE_IN]
            if trade_out and trade_in:
                self._process_swap(trade_out, trade_in, fee_events, context)
                return
            # A trade group with a single leg is unusual; fall through to the
            # generic handling so the leg is not silently lost.

        if not main_events:
            self._emit_standalone_fees(fee_events, context)
            return

        if self.__defi_mode == "skip" and all(self._category(event) in _DEFI_CATEGORIES for event in main_events):
            for event in main_events:
                self._skip(event, f"DeFi event skipped because defi_mode=skip ({self._category(event).name})", context)
            self._emit_standalone_fees(fee_events, context)
            return

        if len(main_events) == 1:
            self._process_single(main_events[0], fee_events, context)
            return

        if all(self._category(event) == _Category.SELF_TRANSFER for event in main_events):
            self._process_self_transfers(main_events, fee_events, context)
            return

        out_events: List[_RotkiEvent] = [event for event in main_events if self._category(event) in _OUT_CATEGORIES]
        in_events: List[_RotkiEvent] = [event for event in main_events if self._category(event) in _IN_CATEGORIES]
        neutral_events: List[_RotkiEvent] = [event for event in main_events if self._category(event) in {_Category.SELF_TRANSFER, _Category.INFORMATIONAL}]

        if out_events and in_events:
            if (
                len(out_events) == 1
                and len(in_events) == 1
                and self._resolve_asset(out_events[0]) == self._resolve_asset(in_events[0])
                and self._category(out_events[0]) in _MOVEMENT_PAIR_CATEGORIES
                and self._category(in_events[0]) in _MOVEMENT_PAIR_CATEGORIES
            ):
                self._emit_intra_group(out_events[0], in_events[0], fee_events, context)
            else:
                self._process_swap(out_events, in_events, fee_events, context)
            self_transfer_events: List[_RotkiEvent] = [event for event in neutral_events if self._category(event) == _Category.SELF_TRANSFER]
            if self_transfer_events:
                self._process_self_transfers(self_transfer_events, [], context)
            for event in neutral_events:
                if self._category(event) == _Category.INFORMATIONAL:
                    self._skip(event, "informational event inside a multi-leg group", context)
            return

        # Multiple events in the same direction (or only neutral events).
        for event in main_events:
            self._process_single(event, [], context)
        if fee_events:
            self._emit_standalone_fees(fee_events, context)

    def _process_swap(
        self,
        out_events: List[_RotkiEvent],
        in_events: List[_RotkiEvent],
        fee_events: List[_RotkiEvent],
        context: _RunContext,
    ) -> None:
        crypto_out: List[_RotkiEvent] = [event for event in out_events if not self._is_fiat(event) and event.amount > ZERO]
        crypto_in: List[_RotkiEvent] = [event for event in in_events if not self._is_fiat(event) and event.amount > ZERO]
        fiat_out: List[_RotkiEvent] = [event for event in out_events if self._is_fiat(event)]
        fiat_in: List[_RotkiEvent] = [event for event in in_events if self._is_fiat(event)]

        for event in out_events + in_events:
            if event.amount <= ZERO:
                self._skip(event, "zero amount", context)

        if not crypto_out and not crypto_in:
            for event in out_events + in_events:
                self._skip(event, "fiat-only event", context)
            return

        # Fair value of the trade: the received side is the best measure of what
        # the disposed side was worth. A fiat leg is even more authoritative.
        fair_value: RP2Decimal = ZERO
        in_fiat_total: RP2Decimal = sum((event.fiat_value for event in crypto_in), ZERO)
        out_fiat_total: RP2Decimal = sum((event.fiat_value for event in crypto_out), ZERO)
        if in_fiat_total > ZERO:
            fair_value = in_fiat_total
        elif out_fiat_total > ZERO:
            fair_value = out_fiat_total

        fiat_leg_total: RP2Decimal = sum((event.amount for event in fiat_in), ZERO)
        if fiat_leg_total <= ZERO:
            fiat_leg_total = sum((event.amount for event in fiat_out), ZERO)
        if fiat_leg_total > ZERO:
            fair_value = fiat_leg_total

        fee_by_asset: Dict[str, RP2Decimal] = {}
        fee_event_by_asset: Dict[str, _RotkiEvent] = {}
        fiat_fee: RP2Decimal = ZERO
        for fee_event in fee_events:
            if self._is_fiat(fee_event):
                fiat_fee += fee_event.amount
            elif fee_event.amount > ZERO:
                fee_asset: str = self._resolve_asset(fee_event)
                fee_by_asset[fee_asset] = fee_by_asset.get(fee_asset, ZERO) + fee_event.amount
                fee_event_by_asset[fee_asset] = fee_event

        emitted: List[AbstractTransaction] = []
        for event in crypto_out:
            asset: str = self._resolve_asset(event)
            crypto_fee: RP2Decimal = fee_by_asset.pop(asset, ZERO)
            leg_fiat_value: RP2Decimal = self._leg_fiat_value(event, fair_value, len(crypto_out) + len(crypto_in))
            emitted.append(
                self._emit_out(
                    event,
                    context,
                    transaction_type=Keyword.SELL.value,
                    crypto_amount=event.amount,
                    crypto_fee=crypto_fee,
                    fiat_value=leg_fiat_value,
                    fiat_fee=ZERO,
                    notes=self._notes(event),
                )
            )

        for event in crypto_in:
            asset = self._resolve_asset(event)
            crypto_fee = fee_by_asset.pop(asset, ZERO)
            leg_fiat_value = self._leg_fiat_value(event, fair_value, len(crypto_out) + len(crypto_in))
            emitted.append(
                self._emit_in(
                    event,
                    context,
                    transaction_type=Keyword.BUY.value,
                    crypto_amount=event.amount,
                    crypto_fee=crypto_fee,
                    fiat_value=leg_fiat_value,
                    fiat_fee=ZERO,
                    notes=self._notes(event),
                )
            )

        if fiat_fee > ZERO and emitted:
            self._attach_fiat_fee(emitted[0], fiat_fee, context)

        for asset, amount in fee_by_asset.items():
            if amount > ZERO:
                self._emit_fee(fee_event_by_asset[asset], asset, amount, ZERO, context)

        for event in fiat_out + fiat_in:
            self.__logger.debug("Consumed fiat leg of a trade: %s", event.raw_data)

    def _leg_fiat_value(self, event: _RotkiEvent, fair_value: RP2Decimal, leg_count: int) -> RP2Decimal:
        if event.fiat_value > ZERO:
            return event.fiat_value
        if leg_count == 2 and fair_value > ZERO:
            return fair_value
        return ZERO

    def _process_exchange_transfer(
        self,
        group: List[_RotkiEvent],
        fee_events: List[_RotkiEvent],
        context: _RunContext,
    ) -> None:
        spend_events: List[_RotkiEvent] = [event for event in group if self._category(event) == _Category.ACCOUNT_WITHDRAWAL]
        receive_events: List[_RotkiEvent] = [event for event in group if self._category(event) == _Category.ACCOUNT_DEPOSIT]

        if spend_events and receive_events:
            spend_event: _RotkiEvent = spend_events[0]
            receive_event: _RotkiEvent = receive_events[0]
            asset: str = self._resolve_asset(spend_event)
            fee: RP2Decimal = ZERO
            other_fees: List[_RotkiEvent] = []
            for fee_event in fee_events:
                if self._is_fiat(fee_event):
                    context.report.append(self._report_entry(fee_event, "fiat fee on exchange transfer cannot be represented as an INTRA fee"))
                elif self._resolve_asset(fee_event) == asset:
                    fee += fee_event.amount
                elif fee_event.amount > ZERO:
                    other_fees.append(fee_event)
            spot_price: str = self._spot_price(spend_event.fiat_value, spend_event.amount)
            if spot_price == Keyword.UNKNOWN.value:
                spot_price = self._spot_price(receive_event.fiat_value, receive_event.amount)
            self._emit_intra(
                spend_event,
                context,
                from_exchange=self._resolve_exchange(spend_event),
                to_exchange=self._resolve_exchange(receive_event),
                crypto_sent=spend_event.amount + fee,
                crypto_received=receive_event.amount,
                spot_price=spot_price,
                notes=self._notes(spend_event, "rotki exchange transfer"),
                unique_id=self._intra_unique_id(spend_event),
            )
            self._emit_standalone_fees(other_fees, context)
            return

        # Only one side is present: treat each non-fee leg as a pending movement.
        non_fee_events: List[_RotkiEvent] = [event for event in group if self._category(event) != _Category.FEE]
        if not non_fee_events:
            self._emit_standalone_fees(fee_events, context)
            return
        for index, event in enumerate(non_fee_events):
            self._process_single(event, fee_events if index == 0 else [], context)

    def _emit_intra_group(
        self,
        out_event: _RotkiEvent,
        in_event: _RotkiEvent,
        fee_events: List[_RotkiEvent],
        context: _RunContext,
    ) -> None:
        asset: str = self._resolve_asset(out_event)
        fee: RP2Decimal = ZERO
        other_fees: List[_RotkiEvent] = []
        for fee_event in fee_events:
            if self._is_fiat(fee_event):
                context.report.append(self._report_entry(fee_event, "fiat fee on a movement cannot be represented as an INTRA fee"))
            elif self._resolve_asset(fee_event) == asset:
                fee += fee_event.amount
            elif fee_event.amount > ZERO:
                other_fees.append(fee_event)
        spot_price: str = self._spot_price(out_event.fiat_value, out_event.amount)
        if spot_price == Keyword.UNKNOWN.value:
            spot_price = self._spot_price(in_event.fiat_value, in_event.amount)
        self._emit_intra(
            out_event,
            context,
            from_exchange=self._resolve_exchange(out_event),
            to_exchange=self._resolve_exchange(in_event),
            crypto_sent=out_event.amount + fee,
            crypto_received=in_event.amount,
            spot_price=spot_price,
            notes=self._notes(out_event, "rotki movement"),
            unique_id=self._intra_unique_id(out_event),
        )
        self._emit_standalone_fees(other_fees, context)

    def _self_transfer_destination(self, event: _RotkiEvent) -> Optional[str]:
        if event.event_type == "transaction to self":
            return self._resolve_exchange(event)

        candidates: List[Any] = [event.address, event.extra_data.get("address"), event.extra_data.get("to_address")]
        counterparty_addresses: Any = event.extra_data.get("counterparty_addresses")
        if isinstance(counterparty_addresses, list):
            candidates.extend(counterparty_addresses)
        for value in candidates:
            if value:
                return str(value).strip()

        # Bitcoin events don't populate the address column: the destination is
        # only in the auto-generated note, e.g. "Transfer 0.1 BTC to bc1q...".
        for note in (event.auto_notes, event.user_notes):
            if not note:
                continue
            match = _TRANSFER_NOTE_REGEX.match(note.strip())
            if match:
                return match.group("address")
        return None

    def _process_self_transfers(
        self,
        events: List[_RotkiEvent],
        fee_events: List[_RotkiEvent],
        context: _RunContext,
    ) -> None:
        consumed_fees: Set[int] = set()
        fees_by_source_asset: Dict[Tuple[str, str], List[Tuple[int, _RotkiEvent]]] = {}
        for index, fee_event in enumerate(fee_events):
            if self._is_fiat(fee_event):
                context.report.append(self._report_entry(fee_event, "fiat fee on a self-transfer cannot be represented as an INTRA fee"))
                consumed_fees.add(index)
            else:
                key = (self._resolve_exchange(fee_event), self._resolve_asset(fee_event))
                fees_by_source_asset.setdefault(key, []).append((index, fee_event))

        assigned_sources: Set[Tuple[str, str]] = set()
        for event in sorted(events, key=lambda item: item.sequence_index):
            if event.amount <= ZERO:
                self._skip(event, "zero or negative amount", context)
                continue
            if self._is_fiat(event):
                self._skip(event, "fiat event", context)
                continue

            asset: str = self._resolve_asset(event)
            source: str = self._resolve_exchange(event)
            destination: Optional[str] = self._self_transfer_destination(event)
            if destination is None:
                self._skip(
                    event,
                    "self-transfer destination not found in the address column or in the event notes; "
                    "add the destination account to rotki or create a manual INTRA transaction",
                    context,
                )
                continue

            key = (source, asset)
            fee: RP2Decimal = ZERO
            source_fees: List[Tuple[int, _RotkiEvent]] = []
            if key not in assigned_sources:
                assigned_sources.add(key)
                source_fees = [(index, fee_event) for index, fee_event in fees_by_source_asset.get(key, []) if fee_event.amount > ZERO]
                fee = sum((fee_event.amount for _, fee_event in source_fees), ZERO)
                for index, _ in source_fees:
                    consumed_fees.add(index)

            spot_price: str = self._spot_price(event.fiat_value, event.amount)
            if fee > ZERO and spot_price == Keyword.UNKNOWN.value:
                for _, fee_event in source_fees:
                    fee_spot_price: str = self._spot_price(fee_event.fiat_value, fee_event.amount)
                    if fee_spot_price != Keyword.UNKNOWN.value:
                        spot_price = fee_spot_price
                        break
            if fee > ZERO and spot_price == Keyword.UNKNOWN.value:
                # RP2 requires a spot price for a non-zero transfer fee. Emit the
                # fee as a standalone disposal instead: it carries its own fiat value.
                for _, fee_event in source_fees:
                    self._emit_fee(fee_event, self._resolve_asset(fee_event), fee_event.amount, fee_event.fiat_value, context)
                fee = ZERO
                context.report.append(self._report_entry(event, "self-transfer fee has no spot price; emitted the fee as a standalone disposal instead"))

            self._emit_intra(
                event,
                context,
                from_exchange=source,
                to_exchange=destination,
                crypto_sent=event.amount + fee,
                crypto_received=event.amount,
                spot_price=spot_price,
                notes=self._notes(event, "rotki self-transfer"),
                unique_id=self._unique_id(event),
            )

        for index, fee_event in enumerate(fee_events):
            if index not in consumed_fees:
                self._emit_standalone_fees([fee_event], context)

    def _process_single(  # pylint: disable=too-many-return-statements
        self,
        event: _RotkiEvent,
        fee_events: List[_RotkiEvent],
        context: _RunContext,
    ) -> None:
        category: _Category = self._category(event)

        if category == _Category.FEE:
            self._emit_standalone_fees([event] + fee_events, context)
            return

        if event.amount == ZERO:
            self._skip(event, "zero amount", context)
            self._emit_standalone_fees(fee_events, context)
            return

        if event.amount < ZERO:
            self._skip(event, "negative amount", context)
            self._emit_standalone_fees(fee_events, context)
            return

        if category == _Category.SELF_TRANSFER:
            self._process_self_transfers([event], fee_events, context)
            return

        if category == _Category.INFORMATIONAL:
            self._skip(event, "informational event", context)
            self._emit_standalone_fees(fee_events, context)
            return

        if category == _Category.UNKNOWN:
            self._handle_unknown(event, fee_events, context)
            return

        if self.__defi_mode == "skip" and category in _DEFI_CATEGORIES:
            self._skip(event, f"DeFi event skipped because defi_mode=skip ({category.name})", context)
            self._emit_standalone_fees(fee_events, context)
            return

        if self._is_fiat(event):
            self._skip(event, "fiat event", context)
            self._emit_standalone_fees(fee_events, context)
            return

        # Split fees into same-asset crypto fees, fiat fees and other assets.
        asset: str = self._resolve_asset(event)
        crypto_fee: RP2Decimal = ZERO
        fiat_fee: RP2Decimal = ZERO
        other_fees: List[_RotkiEvent] = []
        for fee_event in fee_events:
            if self._is_fiat(fee_event):
                fiat_fee += fee_event.amount
            elif self._resolve_asset(fee_event) == asset:
                crypto_fee += fee_event.amount
            elif fee_event.amount > ZERO:
                other_fees.append(fee_event)

        if category in {_Category.ACCOUNT_WITHDRAWAL, _Category.SEND, _Category.BRIDGE_OUT, _Category.MIGRATE_OUT}:
            self._queue_pending(event, _DIRECTION_OUT, crypto_fee, context)
        elif category in {_Category.ACCOUNT_DEPOSIT, _Category.RECEIVE, _Category.BRIDGE_IN, _Category.MIGRATE_IN}:
            self._queue_pending(event, _DIRECTION_IN, crypto_fee, context)
        elif category in _OUT_TRANSACTION_TYPE:
            transaction_type: str = _OUT_TRANSACTION_TYPE[category]
            self._emit_out(
                event,
                context,
                transaction_type=transaction_type,
                crypto_amount=event.amount,
                crypto_fee=crypto_fee,
                fiat_value=event.fiat_value,
                fiat_fee=fiat_fee,
                notes=self._notes(event),
            )
        elif category in _IN_TRANSACTION_TYPE:
            transaction_type = _IN_TRANSACTION_TYPE[category]
            self._emit_in(
                event,
                context,
                transaction_type=transaction_type,
                crypto_amount=event.amount,
                crypto_fee=crypto_fee,
                fiat_value=event.fiat_value,
                fiat_fee=fiat_fee,
                notes=self._notes(event),
            )
        elif category in _SYNTHETIC_PREFIX:
            self._emit_synthetic_intra(event, category, crypto_fee, context)
        else:
            self._handle_unknown(event, fee_events, context)
            return

        if fiat_fee > ZERO:
            if category in _OUT_TRANSACTION_TYPE or category in _IN_TRANSACTION_TYPE:
                # The fee was attached to the transaction by _emit_out/_emit_in.
                pass
            else:
                context.report.append(self._report_entry(event, f"fiat fee of {fiat_fee} could not be attached to a movement"))
        for fee_event in other_fees:
            self._emit_fee(fee_event, self._resolve_asset(fee_event), fee_event.amount, fee_event.fiat_value, context)

    def _handle_unknown(
        self,
        event: _RotkiEvent,
        fee_events: List[_RotkiEvent],
        context: _RunContext,
    ) -> None:
        context.unknown += 1
        reason: str = f"unmapped rotki event type/subtype '{event.event_type}/{event.event_subtype}'"
        if self.__on_unknown == "error":
            raise RP2RuntimeError(f"{reason}: {event.raw_data}")
        if self.__on_unknown == "skip":
            context.report.append(self._report_entry(event, reason))
            context.skipped += 1
            self._emit_standalone_fees(fee_events, context)
            return
        self.__logger.warning("%s: %s", reason, event.raw_data)
        context.report.append(self._report_entry(event, reason))
        # Best-effort fallback based on the exported direction.
        if event.direction == "out":
            self._emit_out(
                event,
                context,
                transaction_type=Keyword.SELL.value,
                crypto_amount=event.amount,
                crypto_fee=ZERO,
                fiat_value=event.fiat_value,
                fiat_fee=ZERO,
                notes=self._notes(event, "fallback mapping: unknown event treated as a disposal"),
            )
        elif event.direction == "in":
            self._emit_in(
                event,
                context,
                transaction_type=Keyword.INCOME.value,
                crypto_amount=event.amount,
                crypto_fee=ZERO,
                fiat_value=event.fiat_value,
                fiat_fee=ZERO,
                notes=self._notes(event, "fallback mapping: unknown event treated as income"),
            )
        else:
            self._skip(event, reason + " (neutral direction)", context)
        if fee_events:
            self._emit_standalone_fees(fee_events, context)

    # ------------------------------------------------------------------
    # Pending intra transactions and cross-group pairing
    # ------------------------------------------------------------------

    def _queue_pending(self, event: _RotkiEvent, direction: str, fee: RP2Decimal, context: _RunContext) -> None:
        category: _Category = self._category(event)
        if category in {_Category.ACCOUNT_WITHDRAWAL, _Category.ACCOUNT_DEPOSIT}:
            kind: str = _PENDING_KIND_CEX if self._is_cex_location(event) else _PENDING_KIND_PLAIN
        elif category in {_Category.BRIDGE_OUT, _Category.BRIDGE_IN}:
            kind = _PENDING_KIND_BRIDGE
        elif category in {_Category.MIGRATE_OUT, _Category.MIGRATE_IN}:
            kind = _PENDING_KIND_MIGRATE
        else:
            kind = _PENDING_KIND_PLAIN

        amount: RP2Decimal = event.amount
        spot_price: str = self._spot_price(event.fiat_value, amount)
        context.pending.append(
            _PendingIntra(
                kind=kind,
                direction=direction,
                event=event,
                asset=self._resolve_asset(event),
                amount=amount,
                fee=fee,
                exchange=self._resolve_exchange(event),
                location=event.location,
                holder=self.account_holder,
                spot_price=spot_price,
                notes=self._notes(event),
            )
        )

    def _resolve_pending(self, context: _RunContext) -> None:
        out_pending: List[_PendingIntra] = [item for item in context.pending if item.direction == _DIRECTION_OUT]
        in_pending: List[_PendingIntra] = [item for item in context.pending if item.direction == _DIRECTION_IN]

        # Score every plausible pair and greedily take the best matches.
        candidates: List[Tuple[int, int, int, _PendingIntra, _PendingIntra]] = []
        for out_index, out_item in enumerate(out_pending):
            for in_index, in_item in enumerate(in_pending):
                score: int = self._pair_score(out_item, in_item)
                if score > 0:
                    candidates.append((score, out_index, in_index, out_item, in_item))
        candidates.sort(key=lambda item: item[0], reverse=True)

        matched_out: Set[int] = set()
        matched_in: Set[int] = set()
        blocked_out: Set[int] = set()
        blocked_in: Set[int] = set()
        for score, out_index, in_index, out_item, in_item in candidates:
            if out_index in matched_out or in_index in matched_in:
                continue
            if out_index in blocked_out or in_index in blocked_in:
                continue
            # Refuse ambiguous matches: if another candidate has the same score
            # and there is no hard identifier (hash/reference) match, leave both
            # sides unpaired and let the report flag them.
            if score < 1000 and self._is_ambiguous(candidates, score, out_index, in_index):
                context.report.append(
                    self._report_entry(
                        out_item.event,
                        f"ambiguous movement match with group {in_item.event.group_identifier}; left unpaired",
                    )
                )
                blocked_out.add(out_index)
                blocked_in.add(in_index)
                continue
            matched_out.add(out_index)
            matched_in.add(in_index)
            self._emit_paired_intra(out_item, in_item, context)

        for index, out_item in enumerate(out_pending):
            if index not in matched_out:
                self._emit_unpaired(out_item, context)
        for index, in_item in enumerate(in_pending):
            if index not in matched_in:
                self._emit_unpaired(in_item, context)

    @staticmethod
    def _is_ambiguous(
        candidates: List[Tuple[int, int, int, _PendingIntra, _PendingIntra]],
        score: int,
        out_index: int,
        in_index: int,
    ) -> bool:
        for other_score, other_out, other_in, _, _ in candidates:
            if other_score != score:
                continue
            if other_out == out_index and other_in != in_index:
                return True
            if other_in == in_index and other_out != out_index:
                return True
        return False

    def _pair_score(self, out_item: _PendingIntra, in_item: _PendingIntra) -> int:
        if out_item.asset != in_item.asset:
            return 0
        if out_item.exchange == in_item.exchange:
            # Account names are taken verbatim from rotki, so the same label can
            # appear on multiple chains. A bridge between two such accounts must
            # still pair even though the DaLI exchange names are identical.
            if not (out_item.kind == _PENDING_KIND_BRIDGE and in_item.kind == _PENDING_KIND_BRIDGE and out_item.location != in_item.location):
                return 0
        if abs((in_item.timestamp - out_item.timestamp).total_seconds()) > self.__pairing_window.total_seconds():
            return 0

        out_hash: Optional[str] = out_item.tx_hash
        in_hash: Optional[str] = in_item.tx_hash
        hash_match: bool = bool(out_hash and in_hash and out_hash == in_hash)

        # Amount compatibility: the received amount can be lower because of
        # network/exchange fees, but it can never be materially higher.
        tolerance: RP2Decimal = max(out_item.fee, out_item.amount * RP2Decimal("0.02"))
        difference: RP2Decimal = out_item.amount - in_item.amount
        if difference < -tolerance:
            return 0
        if difference > tolerance and not hash_match:
            return 0

        score: int = 100
        if hash_match:
            score += 1000
        if out_item.address and in_item.address and out_item.address == in_item.address:
            score += 200
        if difference == ZERO:
            score += 100
        elif abs(difference) <= tolerance:
            score += 50
        time_difference: float = abs((in_item.timestamp - out_item.timestamp).total_seconds())
        if time_difference <= 3600:
            score += 50
        elif time_difference <= 86400:
            score += 20
        if self._is_typical_pair(out_item.kind, in_item.kind):
            score += 100
        return score

    @staticmethod
    def _is_typical_pair(out_kind: str, in_kind: str) -> bool:
        return (out_kind, in_kind) in {
            (_PENDING_KIND_CEX, _PENDING_KIND_PLAIN),
            (_PENDING_KIND_PLAIN, _PENDING_KIND_CEX),
            (_PENDING_KIND_PLAIN, _PENDING_KIND_PLAIN),
            (_PENDING_KIND_BRIDGE, _PENDING_KIND_BRIDGE),
            (_PENDING_KIND_MIGRATE, _PENDING_KIND_MIGRATE),
        }

    def _emit_paired_intra(self, out_item: _PendingIntra, in_item: _PendingIntra, context: _RunContext) -> None:
        spot_price: str = out_item.spot_price
        if spot_price == Keyword.UNKNOWN.value:
            spot_price = in_item.spot_price
        notes: List[str] = []
        for item in (out_item.notes, in_item.notes):
            if item and item not in notes:
                notes.append(item)
        notes.append("rotki matched movement")
        self._emit_intra(
            out_item.event,
            context,
            from_exchange=out_item.exchange,
            to_exchange=in_item.exchange,
            crypto_sent=out_item.amount + out_item.fee,
            crypto_received=in_item.amount,
            spot_price=spot_price,
            notes="; ".join(notes),
            unique_id=self._intra_unique_id(out_item.event, in_item.event),
        )

    def _emit_unpaired(self, item: _PendingIntra, context: _RunContext) -> None:
        if item.direction == _DIRECTION_OUT:
            if item.kind in {_PENDING_KIND_CEX, _PENDING_KIND_BRIDGE, _PENDING_KIND_MIGRATE}:
                if item.kind == _PENDING_KIND_BRIDGE:
                    to_exchange: str = self._synthetic_name("Bridge", item.event)
                elif item.kind == _PENDING_KIND_MIGRATE:
                    to_exchange = self._synthetic_name("Migration", item.event)
                else:
                    to_exchange = self._synthetic_name("External", item.event)
                context.report.append(
                    self._report_entry(
                        item.event,
                        "unpaired outgoing movement; emitted as INTRA with an unknown destination and crypto_received assumed equal to crypto_sent minus fees",
                    )
                )
                self._emit_intra(
                    item.event,
                    context,
                    from_exchange=item.exchange,
                    to_exchange=to_exchange,
                    crypto_sent=item.amount + item.fee,
                    crypto_received=item.amount,
                    spot_price=item.spot_price,
                    notes=item.notes,
                    unique_id=self._intra_unique_id(item.event),
                )
            else:
                # A plain on-chain send with no matching receive is a disposal.
                self._emit_out(
                    item.event,
                    context,
                    transaction_type=Keyword.SELL.value,
                    crypto_amount=item.amount,
                    crypto_fee=item.fee,
                    fiat_value=item.event.fiat_value,
                    fiat_fee=ZERO,
                    notes=self._notes(item.event, "unpaired send treated as a disposal"),
                )
        else:
            if item.kind in {_PENDING_KIND_CEX, _PENDING_KIND_BRIDGE, _PENDING_KIND_MIGRATE}:
                if item.kind == _PENDING_KIND_BRIDGE:
                    from_exchange: str = self._synthetic_name("Bridge", item.event)
                elif item.kind == _PENDING_KIND_MIGRATE:
                    from_exchange = self._synthetic_name("Migration", item.event)
                else:
                    from_exchange = self._synthetic_name("External", item.event)
                context.report.append(
                    self._report_entry(
                        item.event,
                        "unpaired incoming movement from an account that is not in the export; emitted as INTRA from "
                        f"synthetic account '{from_exchange}'. RP2 reports the missing source balance: add earlier history "
                        "or a manual IN transaction to fund it.",
                    )
                )
                self._emit_intra(
                    item.event,
                    context,
                    from_exchange=from_exchange,
                    to_exchange=item.exchange,
                    crypto_sent=item.amount + item.fee,
                    crypto_received=item.amount,
                    spot_price=item.spot_price,
                    notes=item.notes,
                    unique_id=self._intra_unique_id(item.event),
                )
                return
            # A plain on-chain receive with no matching send is income.
            self._emit_in(
                item.event,
                context,
                transaction_type=Keyword.INCOME.value,
                crypto_amount=item.amount,
                crypto_fee=ZERO,
                fiat_value=item.event.fiat_value,
                fiat_fee=ZERO,
                notes=self._notes(item.event, "unpaired receive treated as income"),
            )

    def _emit_synthetic_intra(
        self,
        event: _RotkiEvent,
        category: _Category,
        crypto_fee: RP2Decimal,
        context: _RunContext,
    ) -> None:
        if self.__defi_mode == "skip":
            self._skip(event, f"DeFi/protocol event skipped because defi_mode=skip ({category.name})", context)
            return

        prefix: str = _SYNTHETIC_PREFIX[category]
        synthetic_account: str = self._synthetic_name(prefix, event)
        account: str = self._resolve_exchange(event)
        asset: str = self._resolve_asset(event)
        spot_price: str = self._spot_price(event.fiat_value, event.amount)
        notes: Optional[str] = self._notes(event, f"rotki {category.name.lower().replace('_', ' ')}")
        balance_key: Tuple[str, str] = (synthetic_account, asset)

        if category in {_Category.PROTOCOL_DEPOSIT, _Category.STAKE_DEPOSIT, _Category.BRIDGE_OUT, _Category.MIGRATE_OUT}:
            from_exchange: str = account
            to_exchange: str = synthetic_account
            crypto_sent: Any = event.amount + crypto_fee
            crypto_received: Any = event.amount
            context.synthetic_funded.add(balance_key)
        else:
            if balance_key not in context.synthetic_funded:
                context.report.append(
                    self._report_entry(
                        event,
                        f"no earlier {prefix.lower()} deposit/outflow of {asset} was found in the export; emitted as INTRA "
                        "from the synthetic account and left to RP2 to report the missing balance",
                    )
                )
            from_exchange = synthetic_account
            to_exchange = account
            crypto_sent = event.amount + crypto_fee
            crypto_received = event.amount

        self._emit_intra(
            event,
            context,
            from_exchange=from_exchange,
            to_exchange=to_exchange,
            crypto_sent=crypto_sent,
            crypto_received=crypto_received,
            spot_price=spot_price,
            notes=notes,
            unique_id=self._intra_unique_id(event),
        )

    def _synthetic_name(self, prefix: str, event: _RotkiEvent) -> str:
        name: str = (event.counterparty or event.location_label or event.location or "Unknown").strip()
        return f"{prefix}:{name}"

    # ------------------------------------------------------------------
    # Transaction emitters
    # ------------------------------------------------------------------

    def _emit_in(
        self,
        event: _RotkiEvent,
        context: _RunContext,
        transaction_type: str,
        crypto_amount: RP2Decimal,
        crypto_fee: RP2Decimal,
        fiat_value: RP2Decimal,
        fiat_fee: RP2Decimal,
        notes: Optional[str],
    ) -> InTransaction:
        # InTransaction does not allow both a crypto fee and a fiat fee.
        effective_crypto_fee: RP2Decimal = crypto_fee
        effective_fiat_fee: RP2Decimal = fiat_fee
        if effective_crypto_fee > ZERO and effective_fiat_fee > ZERO:
            context.report.append(self._report_entry(event, "both a crypto fee and a fiat fee were present; keeping the crypto fee"))
            effective_fiat_fee = ZERO

        spot_price: str = self._spot_price(fiat_value, crypto_amount)
        fiat_in_no_fee: Optional[str] = str(fiat_value) if fiat_value > ZERO else None
        fiat_in_with_fee: Optional[str] = str(fiat_value + effective_fiat_fee) if fiat_value > ZERO and effective_fiat_fee > ZERO else None
        transaction = InTransaction(
            plugin=_PLUGIN_NAME,
            unique_id=self._unique_id(event),
            raw_data=event.raw_data,
            timestamp=event.timestamp.isoformat(),
            asset=self._resolve_asset(event),
            exchange=self._resolve_exchange(event),
            holder=self.account_holder,
            transaction_type=transaction_type,
            spot_price=spot_price,
            crypto_in=str(crypto_amount),
            crypto_fee=str(effective_crypto_fee) if effective_crypto_fee > ZERO else None,
            fiat_in_no_fee=fiat_in_no_fee,
            fiat_in_with_fee=fiat_in_with_fee,
            fiat_fee=str(effective_fiat_fee) if effective_fiat_fee > ZERO else None,
            notes=notes,
            fiat_ticker=self._fiat_ticker(),
        )
        context.result.append(transaction)
        context.in_count += 1
        return transaction

    def _emit_out(
        self,
        event: _RotkiEvent,
        context: _RunContext,
        transaction_type: str,
        crypto_amount: RP2Decimal,
        crypto_fee: RP2Decimal,
        fiat_value: RP2Decimal,
        fiat_fee: RP2Decimal,
        notes: Optional[str],
    ) -> OutTransaction:
        spot_price: str = self._spot_price(fiat_value, crypto_amount)
        # In RP2, fiat_out_no_fee is the taxable proceeds, so a fiat-denominated
        # fee must be subtracted from it (fiat_fee is kept for reporting).
        net_fiat_value: RP2Decimal = fiat_value - fiat_fee if fiat_value > ZERO and fiat_fee > ZERO else fiat_value
        fiat_out_no_fee: Optional[str] = str(net_fiat_value) if net_fiat_value > ZERO else None
        transaction = OutTransaction(
            plugin=_PLUGIN_NAME,
            unique_id=self._unique_id(event),
            raw_data=event.raw_data,
            timestamp=event.timestamp.isoformat(),
            asset=self._resolve_asset(event),
            exchange=self._resolve_exchange(event),
            holder=self.account_holder,
            transaction_type=transaction_type,
            spot_price=spot_price,
            crypto_out_no_fee=str(crypto_amount),
            crypto_fee=str(crypto_fee),
            crypto_out_with_fee=str(crypto_amount + crypto_fee),
            fiat_out_no_fee=fiat_out_no_fee,
            fiat_fee=str(fiat_fee) if fiat_fee > ZERO else None,
            notes=notes,
            fiat_ticker=self._fiat_ticker(),
        )
        context.result.append(transaction)
        context.out_count += 1
        return transaction

    def _emit_fee(
        self,
        event: _RotkiEvent,
        asset: str,
        amount: RP2Decimal,
        fiat_value: RP2Decimal,
        context: _RunContext,
    ) -> None:
        spot_price: str = self._spot_price(fiat_value, amount)
        transaction = OutTransaction(
            plugin=_PLUGIN_NAME,
            unique_id=self._unique_id(event),
            raw_data=event.raw_data,
            timestamp=event.timestamp.isoformat(),
            asset=asset,
            exchange=self._resolve_exchange(event),
            holder=self.account_holder,
            transaction_type=Keyword.FEE.value,
            spot_price=spot_price,
            crypto_out_no_fee="0",
            crypto_fee=str(amount),
            crypto_out_with_fee=str(amount),
            fiat_out_no_fee=None,
            fiat_fee=str(fiat_value) if fiat_value > ZERO else None,
            notes=self._notes(event, "rotki fee"),
            fiat_ticker=self._fiat_ticker(),
        )
        context.result.append(transaction)
        context.out_count += 1

    def _emit_standalone_fees(self, fee_events: List[_RotkiEvent], context: _RunContext) -> None:
        for fee_event in fee_events:
            if fee_event.amount <= ZERO:
                continue
            if self._is_fiat(fee_event):
                context.report.append(self._report_entry(fee_event, "standalone fiat fee cannot be represented as a crypto transaction"))
                continue
            self._emit_fee(fee_event, self._resolve_asset(fee_event), fee_event.amount, fee_event.fiat_value, context)

    def _emit_intra(
        self,
        event: _RotkiEvent,
        context: _RunContext,
        from_exchange: str,
        to_exchange: str,
        crypto_sent: Any,
        crypto_received: Any,
        spot_price: str,
        notes: Optional[str],
        unique_id: str,
    ) -> IntraTransaction:
        transaction = IntraTransaction(
            plugin=_PLUGIN_NAME,
            unique_id=unique_id,
            raw_data=event.raw_data,
            timestamp=event.timestamp.isoformat(),
            asset=self._resolve_asset(event),
            from_exchange=from_exchange,
            from_holder=self.account_holder if from_exchange != Keyword.UNKNOWN.value else Keyword.UNKNOWN.value,
            to_exchange=to_exchange,
            to_holder=self.account_holder if to_exchange != Keyword.UNKNOWN.value else Keyword.UNKNOWN.value,
            spot_price=spot_price,
            crypto_sent=str(crypto_sent),
            crypto_received=str(crypto_received),
            notes=notes,
            fiat_ticker=self._fiat_ticker(),
        )
        context.result.append(transaction)
        context.intra_count += 1
        return transaction

    def _attach_fiat_fee(self, transaction: AbstractTransaction, fiat_fee: RP2Decimal, context: _RunContext) -> None:
        # Rebuild the transaction with the fiat fee attached. Both InTransaction
        # and OutTransaction expose the same constructor parameters, so this
        # works for either class.
        parameters: Dict[str, Any] = dict(transaction.constructor_parameter_dictionary)
        parameters[Keyword.FIAT_FEE.value] = str(fiat_fee)
        rebuilt: AbstractTransaction
        if isinstance(transaction, InTransaction):
            if parameters.get(Keyword.CRYPTO_FEE.value):
                self.__logger.warning("A fiat fee was ignored on an IN transaction that already has a crypto fee: %s", transaction.raw_data)
                return
            if parameters.get(Keyword.FIAT_IN_NO_FEE.value) is not None:
                parameters[Keyword.FIAT_IN_WITH_FEE.value] = str(RP2Decimal(parameters[Keyword.FIAT_IN_NO_FEE.value]) + fiat_fee)
            else:
                parameters[Keyword.FIAT_IN_WITH_FEE.value] = None
            rebuilt = InTransaction(**parameters)
        elif isinstance(transaction, OutTransaction):
            if parameters.get(Keyword.FIAT_OUT_NO_FEE.value) is not None:
                net_fiat_value: RP2Decimal = RP2Decimal(parameters[Keyword.FIAT_OUT_NO_FEE.value]) - fiat_fee
                parameters[Keyword.FIAT_OUT_NO_FEE.value] = str(net_fiat_value) if net_fiat_value > ZERO else None
            rebuilt = OutTransaction(**parameters)
        else:
            return
        try:
            index: int = context.result.index(transaction)
        except ValueError:
            self.__logger.warning("Internal error: could not attach fiat fee to transaction: %s", transaction.raw_data)
            return
        context.result[index] = rebuilt

    # ------------------------------------------------------------------
    # Small helpers
    # ------------------------------------------------------------------

    def _spot_price(self, fiat_value: RP2Decimal, amount: RP2Decimal) -> str:
        if fiat_value > ZERO and amount > ZERO:
            return str(fiat_value / amount)
        return Keyword.UNKNOWN.value

    @staticmethod
    def _unique_id(event: _RotkiEvent) -> str:
        if event.identifier:
            return event.identifier
        return f"{event.group_identifier}:{event.sequence_index}"

    @staticmethod
    def _intra_unique_id(event: _RotkiEvent, other: Optional[_RotkiEvent] = None) -> str:
        for candidate in (event, other):
            if candidate is None:
                continue
            for value in (
                candidate.tx_ref,
                candidate.extra_data.get("transaction_id"),
                candidate.extra_data.get("reference"),
            ):
                if value:
                    return str(value)
        return InputPlugin._unique_id(event)

    def _report_entry(self, event: _RotkiEvent, reason: str) -> _ReportEntry:
        return _ReportEntry(
            timestamp=event.timestamp.isoformat(),
            group=event.group_identifier,
            event_type=event.event_type,
            event_subtype=event.event_subtype,
            asset=event.asset_symbol or event.asset,
            amount=str(event.amount),
            reason=reason,
        )

    def _skip(self, event: _RotkiEvent, reason: str, context: _RunContext) -> None:
        context.skipped += 1
        context.report.append(self._report_entry(event, reason))
        self.__logger.debug("Skipping rotki event (%s): %s", reason, event.raw_data)

    @staticmethod
    def _wallet_pairs(context: _RunContext) -> List[Tuple[str, str]]:
        wallets: Set[Tuple[str, str]] = set()
        for transaction in context.result:
            if isinstance(transaction, IntraTransaction):
                wallets.add((transaction.from_exchange, transaction.from_holder))
                wallets.add((transaction.to_exchange, transaction.to_holder))
            elif isinstance(transaction, (InTransaction, OutTransaction)):
                wallets.add((transaction.exchange, transaction.holder))
        return sorted(wallets)

    def _write_report(self, context: _RunContext) -> None:
        lines: List[str] = [
            "Rotki CSV import report",
            f"CSV: {self.__csv_file}",
            f"Rows: {context.rows}",
            f"Groups: {context.groups}",
            f"Emitted: {context.in_count} IN, {context.out_count} OUT, {context.intra_count} INTRA",
            f"Skipped: {context.skipped}",
            f"Unknown event types: {context.unknown}",
            "",
            "Flagged events:",
        ]
        if not context.report:
            lines.append("  (none)")
        else:
            for entry in context.report:
                lines.append(
                    f"  {entry.timestamp} | {entry.event_type}/{entry.event_subtype} | " f"{entry.asset} {entry.amount} | group {entry.group} | {entry.reason}"
                )

        wallets: List[Tuple[str, str]] = self._wallet_pairs(context)
        lines.extend(["", "Wallets (exchange/holder):"])
        if wallets:
            lines.extend(f"  {exchange}/{holder}" for exchange, holder in wallets)
        else:
            lines.append("  (none)")

        invalid_names: Set[str] = set()
        for exchange, holder in wallets:
            for value in (exchange, holder):
                if "/" in value or "," in value:
                    invalid_names.add(value)
        if invalid_names:
            lines.extend(["", "Warnings:"])
            for value in sorted(invalid_names):
                lines.append(f"  Account name contains '/' or ',': {value!r}. Rename it in rotki before using it in " "unused_basis_allocation_wallet_order.")
            for value in sorted(invalid_names):
                self.__logger.warning(
                    "Rotki account name contains '/' or ',': %s. Rename it in rotki before using it in unused_basis_allocation_wallet_order.",
                    value,
                )

        report_text: str = "\n".join(lines) + "\n"

        if self.__report_file is not None:
            try:
                with open(self.__report_file, "w", encoding="utf-8") as report_file:
                    report_file.write(report_text)
                self.__logger.info("Wrote rotki import report to %s", self.__report_file)
            except OSError as exc:
                self.__logger.warning("Could not write rotki import report to %s: %s", self.__report_file, exc)

        if context.report:
            self.__logger.warning(
                "Rotki import flagged %d event(s); set 'report_file' in the plugin configuration for details.",
                len(context.report),
            )
