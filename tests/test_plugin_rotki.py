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

# pylint: disable=protected-access

import csv
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from rp2.plugin.country.us import US
from rp2.rp2_decimal import ZERO, RP2Decimal
from rp2.rp2_error import RP2RuntimeError

from dali.abstract_transaction import AbstractTransaction
from dali.configuration import Keyword
from dali.in_transaction import InTransaction
from dali.intra_transaction import IntraTransaction
from dali.out_transaction import OutTransaction
from dali.plugin.input.csv.rotki import InputPlugin

CSV_FILE: str = "input/test_rotki_export.csv"
ASSET_MAP_FILE: str = "input/rotki_asset_map.json"

BASE_HEADERS: List[str] = [
    "timestamp",
    "event_type",
    "event_subtype",
    "location",
    "location_path",
    "location_label",
    "asset",
    "asset_symbol",
    "amount",
    "fiat_value",
    "identifier",
    "entry_type",
    "group_identifier",
    "sequence_index",
    "direction",
    "extra_data",
]


def _plugin(**kwargs: Any) -> InputPlugin:
    parameters: Dict[str, Any] = {
        "account_holder": "tester",
        "csv_file": CSV_FILE,
        "native_fiat": "USD",
        "timezone": "UTC",
        "asset_map_file": ASSET_MAP_FILE,
    }
    parameters.update(kwargs)
    return InputPlugin(**parameters)


def _load(**kwargs: Any) -> List[AbstractTransaction]:
    return _plugin(**kwargs).load(US())


def _find(
    transactions: List[AbstractTransaction],
    transaction_class: type,
    **criteria: Any,
) -> Any:
    matches = [transaction for transaction in transactions if isinstance(transaction, transaction_class)]
    for key, value in criteria.items():
        matches = [transaction for transaction in matches if getattr(transaction, key) == value]
    assert len(matches) == 1, f"Expected exactly one match for {criteria}, got {len(matches)}: {matches}"
    return matches[0]


def _write_csv(
    path: Path,
    rows: List[Dict[str, str]],
    headers: Optional[List[str]] = None,
    delimiter: str = ",",
) -> Path:
    fieldnames: List[str] = headers if headers is not None else BASE_HEADERS
    with open(path, "w", newline="", encoding="utf-8") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=fieldnames, delimiter=delimiter, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    return path


def _row(**overrides: str) -> Dict[str, str]:
    row: Dict[str, str] = {
        "timestamp": "01/02/2024 10:00:00 UTC",
        "event_type": "receive",
        "event_subtype": "airdrop",
        "location": "ethereum",
        "location_path": "Blockchains > Ethereum",
        "location_label": "0xabc",
        "asset": "ETH",
        "asset_symbol": "ETH",
        "amount": "1",
        "fiat_value": "3000",
        "identifier": "1",
        "entry_type": "evm event",
        "group_identifier": "g1",
        "sequence_index": "0",
        "direction": "in",
        "extra_data": "",
    }
    row.update(overrides)
    return row


class TestRotkiCsv:  # pylint: disable=too-many-public-methods
    def test_load_counts_and_ordering(self) -> None:
        result: List[AbstractTransaction] = _load()

        assert len(result) == 28
        assert sum(isinstance(transaction, InTransaction) for transaction in result) == 12
        assert sum(isinstance(transaction, OutTransaction) for transaction in result) == 8
        assert sum(isinstance(transaction, IntraTransaction) for transaction in result) == 8

        timestamps: List[datetime] = [datetime.fromisoformat(transaction.timestamp.replace(" ", "T", 1)) for transaction in result]
        assert timestamps == sorted(timestamps)

    def test_buy_with_fiat_fee(self) -> None:
        transaction: InTransaction = _find(
            _load(),
            InTransaction,
            asset="ETH",
            exchange="Kraken Main",
            transaction_type=Keyword.BUY.value.capitalize(),
        )

        assert transaction.holder == "tester"
        assert transaction.timestamp == "2024-02-01 10:00:00+0000"
        assert RP2Decimal(transaction.crypto_in) == RP2Decimal("3.1")
        assert transaction.crypto_fee is None
        assert RP2Decimal(str(transaction.spot_price)) == RP2Decimal("3000")
        assert RP2Decimal(str(transaction.fiat_in_no_fee)) == RP2Decimal("9300")
        assert RP2Decimal(str(transaction.fiat_in_with_fee)) == RP2Decimal("9310")
        assert RP2Decimal(str(transaction.fiat_fee)) == RP2Decimal("10")

    def test_sell_with_fiat_fee(self) -> None:
        transaction: OutTransaction = _find(
            _load(),
            OutTransaction,
            asset="BTC",
            transaction_type=Keyword.SELL.value.capitalize(),
        )

        assert transaction.exchange == "Kraken Main"
        assert transaction.timestamp == "2024-02-02 11:00:00+0000"
        assert RP2Decimal(transaction.crypto_out_no_fee) == RP2Decimal("0.5")
        assert RP2Decimal(transaction.crypto_fee) == ZERO
        assert RP2Decimal(str(transaction.crypto_out_with_fee)) == RP2Decimal("0.5")
        assert RP2Decimal(str(transaction.spot_price)) == RP2Decimal("40000")
        # The fiat fee is deducted from the taxable proceeds.
        assert RP2Decimal(str(transaction.fiat_out_no_fee)) == RP2Decimal("19980")
        assert RP2Decimal(str(transaction.fiat_fee)) == RP2Decimal("20")

    def test_crypto_to_crypto_swap(self) -> None:
        result: List[AbstractTransaction] = _load()
        eth_sell: OutTransaction = _find(
            result,
            OutTransaction,
            asset="ETH",
            transaction_type=Keyword.SELL.value.capitalize(),
            exchange="0xabc",
            timestamp="2024-02-03 12:00:00+0000",
        )
        dai_buy: InTransaction = _find(
            result,
            InTransaction,
            asset="DAI",
            transaction_type=Keyword.BUY.value.capitalize(),
            exchange="0xabc",
            timestamp="2024-02-03 12:00:00+0000",
        )

        assert RP2Decimal(eth_sell.crypto_out_no_fee) == RP2Decimal("1")
        assert RP2Decimal(eth_sell.crypto_fee) == RP2Decimal("0.01")
        assert RP2Decimal(str(eth_sell.crypto_out_with_fee)) == RP2Decimal("1.01")
        assert RP2Decimal(str(eth_sell.spot_price)) == RP2Decimal("3000")
        assert RP2Decimal(str(eth_sell.fiat_out_no_fee)) == RP2Decimal("3000")
        assert "counterparty=uniswap" in str(eth_sell.notes)

        assert RP2Decimal(dai_buy.crypto_in) == RP2Decimal("3000")
        assert RP2Decimal(str(dai_buy.spot_price)) == RP2Decimal("1")
        assert RP2Decimal(str(dai_buy.fiat_in_no_fee)) == RP2Decimal("3000")

    def test_income_events(self) -> None:
        result: List[AbstractTransaction] = _load()

        airdrop: InTransaction = _find(result, InTransaction, asset="ARB")
        assert airdrop.transaction_type == Keyword.AIRDROP.value.capitalize()
        assert RP2Decimal(airdrop.crypto_in) == RP2Decimal("100")
        assert RP2Decimal(str(airdrop.spot_price)) == RP2Decimal("1.5")

        staking: InTransaction = _find(result, InTransaction, asset="ETH", transaction_type=Keyword.STAKING.value.capitalize())
        assert RP2Decimal(staking.crypto_in) == RP2Decimal("0.05")

        interest: InTransaction = _find(result, InTransaction, asset="USDC", transaction_type=Keyword.INTEREST.value.capitalize())
        assert RP2Decimal(interest.crypto_in) == RP2Decimal("10")

    def test_unpaired_on_chain_send_is_disposal(self) -> None:
        transaction: OutTransaction = _find(
            _load(),
            OutTransaction,
            timestamp="2024-02-07 16:00:00+0000",
        )

        assert transaction.asset == "ETH"
        assert transaction.transaction_type == Keyword.SELL.value.capitalize()
        assert RP2Decimal(transaction.crypto_out_no_fee) == RP2Decimal("0.2")
        assert "unpaired send treated as a disposal" in str(transaction.notes)

    def test_unpaired_on_chain_receive_is_income(self) -> None:
        transaction: InTransaction = _find(
            _load(),
            InTransaction,
            timestamp="2024-02-08 17:00:00+0000",
        )

        assert transaction.asset == "ETH"
        assert transaction.exchange == "0xdef"
        assert transaction.transaction_type == Keyword.INCOME.value.capitalize()
        assert "unpaired receive treated as income" in str(transaction.notes)

    def test_paired_cex_withdrawals(self) -> None:
        result: List[AbstractTransaction] = _load()

        fund: IntraTransaction = _find(result, IntraTransaction, unique_id="fund")
        assert fund.asset == "ETH"
        assert fund.from_exchange == "Kraken Main"
        assert fund.to_exchange == "0xabc"
        assert RP2Decimal(fund.crypto_sent) == RP2Decimal("2")
        assert RP2Decimal(fund.crypto_received) == RP2Decimal("1.995")
        assert RP2Decimal(str(fund.spot_price)) == RP2Decimal("3000")

        pair: IntraTransaction = _find(result, IntraTransaction, unique_id="pair")
        assert RP2Decimal(pair.crypto_sent) == RP2Decimal("1")
        assert RP2Decimal(pair.crypto_received) == RP2Decimal("0.995")

    def test_unpaired_cex_deposit_is_synthetic_intra(self, tmp_path: Path) -> None:
        report_file: Path = tmp_path / "report.txt"
        result: List[AbstractTransaction] = _load(report_file=str(report_file))

        deposit: IntraTransaction = _find(result, IntraTransaction, asset="BTC")
        assert deposit.from_exchange == "External:Kraken Main"
        assert deposit.to_exchange == "Kraken Main"
        assert RP2Decimal(deposit.crypto_sent) == RP2Decimal("0.1")
        assert RP2Decimal(deposit.crypto_received) == RP2Decimal("0.1")

        report: str = report_file.read_text(encoding="utf-8")
        assert "unpaired incoming movement from an account that is not in the export" in report
        assert "RP2 reports the missing source balance" in report

    def test_protocol_deposit_and_withdrawal(self) -> None:
        result: List[AbstractTransaction] = _load()

        deposit: IntraTransaction = _find(result, IntraTransaction, unique_id="aave1")
        assert deposit.asset == "USDC"
        assert deposit.from_exchange == "0xabc"
        assert deposit.to_exchange == "Protocol:aave"
        assert RP2Decimal(deposit.crypto_sent) == RP2Decimal("500")
        assert RP2Decimal(deposit.crypto_received) == RP2Decimal("500")

        withdrawal: IntraTransaction = _find(result, IntraTransaction, unique_id="aave2")
        assert withdrawal.from_exchange == "Protocol:aave"
        assert withdrawal.to_exchange == "0xabc"
        assert RP2Decimal(withdrawal.crypto_sent) == RP2Decimal("500")
        assert RP2Decimal(withdrawal.crypto_received) == RP2Decimal("500")

    def test_borrow_and_repay_are_buy_and_sell(self) -> None:
        result: List[AbstractTransaction] = _load()

        borrow: InTransaction = _find(result, InTransaction, timestamp="2024-02-13 22:00:00+0000")
        assert borrow.asset == "DAI"
        assert borrow.transaction_type == Keyword.BUY.value.capitalize()
        assert RP2Decimal(borrow.crypto_in) == RP2Decimal("1000")
        assert RP2Decimal(str(borrow.fiat_in_no_fee)) == RP2Decimal("1000")

        repay: OutTransaction = _find(result, OutTransaction, timestamp="2024-02-14 23:00:00+0000")
        assert repay.asset == "DAI"
        assert repay.transaction_type == Keyword.SELL.value.capitalize()
        assert RP2Decimal(repay.crypto_out_no_fee) == RP2Decimal("500")
        assert RP2Decimal(str(repay.fiat_out_no_fee)) == RP2Decimal("500")

    def test_bridge_is_paired_across_chains(self) -> None:
        transaction: IntraTransaction = _find(_load(), IntraTransaction, unique_id="bridge")

        assert transaction.asset == "ETH"
        assert transaction.from_exchange == "0xabc"
        assert transaction.to_exchange == "0xabc"
        assert RP2Decimal(transaction.crypto_sent) == RP2Decimal("0.1")
        assert RP2Decimal(transaction.crypto_received) == RP2Decimal("0.1")

    def test_exchange_transfer_with_fee(self) -> None:
        result: List[AbstractTransaction] = _load()
        transfers: List[IntraTransaction] = [
            transaction
            for transaction in result
            if isinstance(transaction, IntraTransaction) and transaction.asset == "USDC" and transaction.from_exchange == "Kraken Main"
        ]

        assert len(transfers) == 1
        transfer: IntraTransaction = transfers[0]
        assert transfer.to_exchange == "0xabc"
        assert RP2Decimal(transfer.crypto_sent) == RP2Decimal("600")
        assert RP2Decimal(transfer.crypto_received) == RP2Decimal("599.5")
        assert RP2Decimal(str(transfer.spot_price)) == RP2Decimal("1")

    def test_cross_wallet_self_transfer(self) -> None:
        result: List[AbstractTransaction] = _load()

        transfer: IntraTransaction = _find(result, IntraTransaction, unique_id="39")
        assert transfer.asset == "ETH"
        assert transfer.from_exchange == "0xabc"
        assert transfer.to_exchange == "0xdef"
        assert RP2Decimal(transfer.crypto_sent) == RP2Decimal("1.001")
        assert RP2Decimal(transfer.crypto_received) == RP2Decimal("1")
        assert RP2Decimal(str(transfer.spot_price)) == RP2Decimal("3000")

        # The transfer fee is embedded in the INTRA (sent - received), not
        # emitted as a separate OUT transaction.
        assert not any(transaction.unique_id == "40" for transaction in result)

    def test_transaction_to_self_without_fee(self, tmp_path: Path) -> None:
        path: Path = tmp_path / "rotki_self.csv"
        _write_csv(
            path,
            [
                _row(
                    event_type="transaction to self",
                    event_subtype="none",
                    direction="neutral",
                    amount="1",
                    fiat_value="3000",
                    group_identifier="g-selfloop",
                    identifier="50",
                )
            ],
        )

        result: List[AbstractTransaction] = _plugin(csv_file=str(path)).load(US())

        assert len(result) == 1
        transfer: IntraTransaction = _find(result, IntraTransaction)
        assert isinstance(transfer, IntraTransaction)
        assert transfer.from_exchange == "0xabc"
        assert transfer.to_exchange == "0xabc"
        assert RP2Decimal(transfer.crypto_sent) == RP2Decimal("1")
        assert RP2Decimal(transfer.crypto_received) == RP2Decimal("1")

    def test_bitcoin_transfer_destination_from_notes(self, tmp_path: Path) -> None:
        path: Path = tmp_path / "rotki_btc.csv"
        headers: List[str] = BASE_HEADERS + ["auto_notes"]
        _write_csv(
            path,
            [
                _row(
                    event_type="transfer",
                    event_subtype="none",
                    location="bitcoin",
                    location_path="Blockchains > Bitcoin",
                    location_label="bc1qsource",
                    asset="BTC",
                    asset_symbol="BTC",
                    amount="0.05",
                    fiat_value="2000",
                    direction="neutral",
                    group_identifier="g-btc-transfer",
                    identifier="51",
                    auto_notes="Transfer 0.05 BTC to bc1qdestination",
                )
            ],
            headers=headers,
        )

        result: List[AbstractTransaction] = _plugin(csv_file=str(path)).load(US())

        assert len(result) == 1
        transfer: IntraTransaction = _find(result, IntraTransaction)
        assert isinstance(transfer, IntraTransaction)
        assert transfer.from_exchange == "bc1qsource"
        assert transfer.to_exchange == "bc1qdestination"
        assert RP2Decimal(transfer.crypto_sent) == RP2Decimal("0.05")
        assert RP2Decimal(transfer.crypto_received) == RP2Decimal("0.05")

    def test_bitcoin_transfer_without_destination_is_skipped(self, tmp_path: Path) -> None:
        path: Path = tmp_path / "rotki_btc_missing.csv"
        report_file: Path = tmp_path / "report.txt"
        _write_csv(
            path,
            [
                _row(
                    event_type="transfer",
                    event_subtype="none",
                    location="bitcoin",
                    location_path="Blockchains > Bitcoin",
                    location_label="bc1qsource",
                    asset="BTC",
                    asset_symbol="BTC",
                    amount="0.05",
                    fiat_value="2000",
                    direction="neutral",
                    group_identifier="g-btc-missing",
                    identifier="52",
                )
            ],
        )

        result: List[AbstractTransaction] = _plugin(csv_file=str(path), report_file=str(report_file)).load(US())

        assert result == []
        report: str = report_file.read_text(encoding="utf-8")
        assert "self-transfer destination not found" in report

    def test_multiple_self_transfers_share_one_fee(self, tmp_path: Path) -> None:
        path: Path = tmp_path / "rotki_multi_self.csv"
        headers: List[str] = BASE_HEADERS + ["address"]
        common: Dict[str, str] = {
            "event_type": "transfer",
            "location": "ethereum",
            "location_path": "Blockchains > Ethereum",
            "location_label": "0xabc",
            "asset": "ETH",
            "asset_symbol": "ETH",
            "group_identifier": "g-multi-self",
        }
        _write_csv(
            path,
            [
                _row(
                    event_subtype="none", direction="neutral", amount="0.5", fiat_value="1500", address="0xdef", sequence_index="0", identifier="60", **common
                ),
                _row(
                    event_subtype="none", direction="neutral", amount="0.5", fiat_value="1500", address="0x123", sequence_index="1", identifier="61", **common
                ),
                _row(event_subtype="fee", direction="out", amount="0.001", fiat_value="3", sequence_index="2", identifier="62", extra_data="", **common),
            ],
            headers=headers,
        )

        result: List[AbstractTransaction] = _plugin(csv_file=str(path)).load(US())

        transfers: List[IntraTransaction] = [transaction for transaction in result if isinstance(transaction, IntraTransaction)]
        assert len(transfers) == 2
        sent: RP2Decimal = sum((RP2Decimal(transaction.crypto_sent) for transaction in transfers), ZERO)
        received: RP2Decimal = sum((RP2Decimal(transaction.crypto_received) for transaction in transfers), ZERO)
        assert sent - received == RP2Decimal("0.001")

    def test_protocol_withdrawal_without_deposit_is_synthetic_intra(self, tmp_path: Path) -> None:
        path: Path = tmp_path / "rotki_protocol.csv"
        headers: List[str] = BASE_HEADERS + ["counterparty"]
        report_file: Path = tmp_path / "report.txt"
        _write_csv(
            path,
            [
                _row(
                    event_type="withdrawal",
                    event_subtype="withdraw from protocol",
                    direction="in",
                    asset="USDC",
                    asset_symbol="USDC",
                    amount="500",
                    fiat_value="500",
                    counterparty="aave",
                    group_identifier="g-protocol-withdraw",
                    identifier="70",
                )
            ],
            headers=headers,
        )

        result: List[AbstractTransaction] = _plugin(csv_file=str(path), report_file=str(report_file)).load(US())

        assert len(result) == 1
        transfer: IntraTransaction = _find(result, IntraTransaction)
        assert isinstance(transfer, IntraTransaction)
        assert transfer.from_exchange == "Protocol:aave"
        assert transfer.to_exchange == "0xabc"
        report: str = report_file.read_text(encoding="utf-8")
        assert "emitted as INTRA from the synthetic account" in report

    def test_report_wallet_summary_and_name_warning(self, tmp_path: Path) -> None:
        path: Path = tmp_path / "rotki_wallet.csv"
        report_file: Path = tmp_path / "report.txt"
        _write_csv(path, [_row(location_label="Kraken/Main")])

        _plugin(csv_file=str(path), report_file=str(report_file)).load(US())

        report: str = report_file.read_text(encoding="utf-8")
        assert "Wallets (exchange/holder):" in report
        assert "Kraken/Main/tester" in report
        assert "Account name contains '/' or ','" in report

    def test_donation_loss_and_fee(self) -> None:
        result: List[AbstractTransaction] = _load()

        donation: OutTransaction = _find(result, OutTransaction, transaction_type=Keyword.DONATE.value.capitalize())
        assert donation.asset == "ETH"
        assert RP2Decimal(donation.crypto_out_no_fee) == RP2Decimal("0.01")

        loss: OutTransaction = _find(result, OutTransaction, transaction_type=Keyword.LOST.value.capitalize())
        assert loss.asset == "USDC"
        assert RP2Decimal(loss.crypto_out_no_fee) == RP2Decimal("50")

        fee: OutTransaction = _find(result, OutTransaction, timestamp="2024-02-18 11:00:00+0000")
        assert fee.transaction_type == Keyword.FEE.value.capitalize()
        assert RP2Decimal(fee.crypto_out_no_fee) == ZERO
        assert RP2Decimal(fee.crypto_fee) == RP2Decimal("0.001")
        assert RP2Decimal(str(fee.fiat_fee)) == RP2Decimal("3")

    def test_nft_mint(self) -> None:
        transaction: InTransaction = _find(_load(), InTransaction, asset="NFT")

        assert transaction.transaction_type == Keyword.BUY.value.capitalize()
        assert RP2Decimal(transaction.crypto_in) == RP2Decimal("1")
        assert RP2Decimal(str(transaction.fiat_in_no_fee)) == RP2Decimal("200")

    def test_token_migration_is_a_swap(self) -> None:
        result: List[AbstractTransaction] = _load()
        old_sell: OutTransaction = _find(result, OutTransaction, asset="OLD")
        new_buy: InTransaction = _find(result, InTransaction, asset="NEW")

        assert RP2Decimal(old_sell.crypto_out_no_fee) == RP2Decimal("100")
        assert RP2Decimal(str(old_sell.spot_price)) == RP2Decimal("1")
        assert RP2Decimal(new_buy.crypto_in) == RP2Decimal("100")
        assert RP2Decimal(str(new_buy.spot_price)) == RP2Decimal("1")

    def test_asset_map_and_account_names(self) -> None:
        result: List[AbstractTransaction] = _load()

        # The EVM identifier is mapped to the ARB symbol by the asset map.
        assert any(transaction.asset == "ARB" for transaction in result)
        assert not any(transaction.asset.startswith("eip155:") for transaction in result)

        # rotki account labels are used verbatim.
        assert any(getattr(transaction, "exchange", None) == "Kraken Main" for transaction in result)
        eth_sell: OutTransaction = _find(
            result,
            OutTransaction,
            asset="ETH",
            transaction_type=Keyword.SELL.value.capitalize(),
            exchange="0xabc",
            timestamp="2024-02-03 12:00:00+0000",
        )
        assert eth_sell.exchange == "0xabc"

    def test_report_file(self, tmp_path: Path) -> None:
        report_file: Path = tmp_path / "rotki_report.txt"
        _load(report_file=str(report_file))

        report: str = report_file.read_text(encoding="utf-8")
        assert "Rotki CSV import report" in report
        assert "Rows: 45" in report
        assert "Groups: 31" in report
        assert "informational/approve" in report
        assert "fiat event" in report

    def test_fiat_currency_inference_and_ticker(self) -> None:
        # native_fiat is EUR but the export is in USD: dali must convert from USD.
        result: List[AbstractTransaction] = _load(native_fiat="EUR")
        assert all(transaction.fiat_ticker == "USD" for transaction in result)

        # If the export currency is the native fiat, no ticker is needed.
        result_native: List[AbstractTransaction] = _load(native_fiat="USD")
        assert all(transaction.fiat_ticker is None for transaction in result_native)

        # An explicit fiat_currency wins over inference.
        result_explicit: List[AbstractTransaction] = _load(native_fiat="EUR", fiat_currency="USD")
        assert all(transaction.fiat_ticker == "USD" for transaction in result_explicit)

    def test_defi_mode_skip(self, tmp_path: Path) -> None:
        report_file: Path = tmp_path / "report.txt"
        result: List[AbstractTransaction] = _load(defi_mode="skip", report_file=str(report_file))

        assert not any(transaction.unique_id in {"aave1", "aave2", "bridge"} for transaction in result)
        assert not any(transaction.asset == "NEW" for transaction in result)
        assert not any(isinstance(transaction, OutTransaction) and transaction.asset == "OLD" for transaction in result)
        assert not any(isinstance(transaction, InTransaction) and transaction.timestamp == "2024-02-13 22:00:00+0000" for transaction in result)
        assert not any(isinstance(transaction, OutTransaction) and transaction.timestamp == "2024-02-14 23:00:00+0000" for transaction in result)
        report: str = report_file.read_text(encoding="utf-8")
        assert "defi_mode=skip" in report

    def test_delimiter(self, tmp_path: Path) -> None:
        path: Path = tmp_path / "rotki_semicolon.csv"
        _write_csv(path, [_row()], delimiter=";")

        result: List[AbstractTransaction] = _plugin(csv_file=str(path), delimiter=";").load(US())

        assert len(result) == 1
        assert isinstance(result[0], InTransaction)
        assert result[0].asset == "ETH"

    def test_header_order_is_irrelevant(self, tmp_path: Path) -> None:
        path: Path = tmp_path / "rotki_shuffled.csv"
        headers: List[str] = list(reversed(BASE_HEADERS))
        _write_csv(path, [_row()], headers=headers)

        result: List[AbstractTransaction] = _plugin(csv_file=str(path)).load(US())

        assert len(result) == 1
        assert result[0].asset == "ETH"
        assert result[0].timestamp == "2024-02-01 10:00:00+0000"

    def test_optional_columns_are_optional(self, tmp_path: Path) -> None:
        path: Path = tmp_path / "rotki_minimal.csv"
        headers: List[str] = [header for header in BASE_HEADERS if header not in {"location_path", "direction", "extra_data"}]
        row: Dict[str, str] = _row()
        for header in ("location_path", "direction", "extra_data"):
            row.pop(header)
        _write_csv(path, [row], headers=headers)

        result: List[AbstractTransaction] = _plugin(csv_file=str(path)).load(US())

        assert len(result) == 1
        assert isinstance(result[0], InTransaction)

    def test_missing_required_headers(self, tmp_path: Path) -> None:
        path: Path = tmp_path / "rotki_bad_header.csv"
        _write_csv(path, [_row()], headers=["timestamp", "event_type", "amount"])

        with pytest.raises(RP2RuntimeError, match="missing required column"):
            _plugin(csv_file=str(path)).load(US())

    def test_empty_csv(self, tmp_path: Path) -> None:
        path: Path = tmp_path / "rotki_empty.csv"
        _write_csv(path, [])

        assert _plugin(csv_file=str(path)).load(US()) == []

    def test_unknown_event_warn(self, tmp_path: Path) -> None:
        path: Path = tmp_path / "rotki_unknown.csv"
        _write_csv(
            path,
            [
                _row(
                    event_type="mystery",
                    event_subtype="none",
                    direction="out",
                    group_identifier="g-unknown",
                )
            ],
        )

        result: List[AbstractTransaction] = _plugin(csv_file=str(path), on_unknown="warn").load(US())

        assert len(result) == 1
        assert isinstance(result[0], OutTransaction)
        assert result[0].transaction_type == Keyword.SELL.value.capitalize()

    def test_unknown_event_error(self, tmp_path: Path) -> None:
        path: Path = tmp_path / "rotki_unknown.csv"
        _write_csv(path, [_row(event_type="mystery", event_subtype="none")])

        with pytest.raises(RP2RuntimeError, match="unmapped rotki event type"):
            _plugin(csv_file=str(path), on_unknown="error").load(US())

    def test_unknown_event_skip(self, tmp_path: Path) -> None:
        path: Path = tmp_path / "rotki_unknown.csv"
        _write_csv(path, [_row(event_type="mystery", event_subtype="none")])

        result: List[AbstractTransaction] = _plugin(csv_file=str(path), on_unknown="skip").load(US())

        assert result == []

    def test_extra_data_parsing(self) -> None:
        assert InputPlugin._parse_extra_data("{'transaction_id': '0xabc', 'fee': '0.1'}") == {
            "transaction_id": "0xabc",
            "fee": "0.1",
        }
        assert InputPlugin._parse_extra_data('{"transaction_id": "0xabc"}') == {"transaction_id": "0xabc"}
        assert InputPlugin._parse_extra_data("") == {}
        assert InputPlugin._parse_extra_data("None") == {}
        assert InputPlugin._parse_extra_data("not a dict") == {}

    def test_timestamp_parsing(self) -> None:
        plugin: InputPlugin = _plugin()

        assert plugin._parse_timestamp("2024-01-02T03:04:05+02:00") == datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=2)))
        assert plugin._parse_timestamp("2024-01-02T03:04:05Z") == datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        assert plugin._parse_timestamp("02/01/2024 03:04:05 UTC") == datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        assert plugin._parse_timestamp("2024-01-02 03:04:05 +0200") == datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=2)))

        formatted_plugin: InputPlugin = _plugin(date_format="%Y/%m/%d %H:%M:%S")
        assert formatted_plugin._parse_timestamp("2024/01/02 03:04:05") == datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

        with pytest.raises(RP2RuntimeError, match="could not parse timestamp"):
            plugin._parse_timestamp("not a timestamp")

    def test_invalid_configuration(self) -> None:
        with pytest.raises(RP2RuntimeError, match="delimiter must be a single character"):
            _plugin(delimiter=";;")

        with pytest.raises(RP2RuntimeError, match="Unknown timezone"):
            _plugin(timezone="Mars/Olympus")

        with pytest.raises(RP2RuntimeError, match="defi_mode must be"):
            _plugin(defi_mode="magic")

        with pytest.raises(RP2RuntimeError, match="on_unknown must be"):
            _plugin(on_unknown="ignore")

        with pytest.raises(RP2RuntimeError, match="pairing_window_hours must be positive"):
            _plugin(pairing_window_hours=0)
