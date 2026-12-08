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

from configparser import ConfigParser
from pathlib import Path
from typing import Any, Dict, List

from dali.abstract_transaction import AbstractTransaction
from dali.configuration import DEFAULT_CONFIGURATION, Keyword
from dali.configuration_generator import generate_configuration_file
from dali.in_transaction import InTransaction


def _configuration() -> Dict[str, Any]:
    configuration: Dict[str, Any] = dict(DEFAULT_CONFIGURATION)
    configuration[Keyword.NATIVE_FIAT.value] = "USD"
    return configuration


def _transactions() -> List[AbstractTransaction]:
    return [
        InTransaction(
            plugin="test",
            unique_id="1",
            raw_data="test",
            timestamp="2024-01-01 00:00:00+0000",
            asset="BTC",
            exchange="Kraken",
            holder="tester",
            transaction_type=Keyword.BUY.value,
            spot_price="1",
            crypto_in="1",
            fiat_in_no_fee="1",
        )
    ]


def _read(path: Path) -> ConfigParser:
    parser: ConfigParser = ConfigParser(interpolation=None)
    parser.optionxform = str  # type: ignore[assignment]
    parser.read_string(path.read_text(encoding="utf-8"))
    return parser


def test_unknown_sections_are_preserved(tmp_path: Path) -> None:
    output_file: Path = tmp_path / "crypto_data.ini"
    output_file.write_text(
        "[general]\n"
        "assets = STALE\n"
        "\n"
        "[country.us]\n"
        "timezone = America/New_York\n"
        "unused_basis_allocation_method = fifo\n"
        "unused_basis_allocation_wallet_order = Kraken/tester, 0xabc/tester\n"
        "\n"
        "[accounting_methods]\n"
        "fifo = true\n",
        encoding="utf-8",
    )

    generate_configuration_file(str(tmp_path), "", "crypto_data.ini", _transactions(), _configuration())

    parser: ConfigParser = _read(output_file)
    # DaLI-owned sections are regenerated.
    assert parser.get("general", "assets") == "BTC"
    # User-owned sections survive verbatim.
    assert parser.get("country.us", "timezone") == "America/New_York"
    assert parser.get("country.us", "unused_basis_allocation_method") == "fifo"
    assert parser.get("country.us", "unused_basis_allocation_wallet_order") == "Kraken/tester, 0xabc/tester"
    assert parser.get("accounting_methods", "fifo") == "true"


def test_malformed_existing_file_is_regenerated(tmp_path: Path) -> None:
    output_file: Path = tmp_path / "crypto_data.ini"
    output_file.write_text("this is not a valid ini file\n", encoding="utf-8")

    generate_configuration_file(str(tmp_path), "", "crypto_data.ini", _transactions(), _configuration())

    parser: ConfigParser = _read(output_file)
    assert parser.get("general", "assets") == "BTC"
    assert not parser.has_section("country.us")
