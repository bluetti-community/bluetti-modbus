"""Tests for script/raw_capture.py, against modbus_connection's mock unit."""

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest
from modbus_connection.exceptions import (
    IllegalDataAddressError,
    ModbusTimeoutError,
    ServerDeviceFailureError,
)
from modbus_connection.mock import MockModbusConnection

from bluetti_modbus_lib import get_device

BALCO500_PLAN = [
    (50001, 31),
    (50200, 50),
    (50250, 22),
    (51001, 8),
    (51200, 25),
    (51234, 16),
    (53001, 12),
    (57001, 1),
    (57009, 2),
    (57016, 2),
    (57020, 1),
]

# A serial's four words as a real unit could hold them: none of them may
# reach the capture file.
REAL_SERIAL = (0x1111, 0x2222, 0x3333, 0x4444)


@pytest.fixture
def capture(monkeypatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "raw_capture", Path(__file__).parents[1] / "script" / "raw_capture.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def mock_conn(capture, monkeypatch) -> MockModbusConnection:
    """A Balco 500 on a mock link: every polled register 0, real-looking serials."""
    conn = MockModbusConnection()
    unit = conn.for_unit(1)
    for low, high in get_device("balco500").readable_ranges():
        for address in range(low, high + 1):
            unit.holding[address] = 0
    for address in (50206, 51206, 53007):
        for offset, word in enumerate(REAL_SERIAL):
            unit.holding[address + offset] = word
    unit.holding[57020] = 2  # Self-Consumption: a working mode the enum maps
    unit.holding[51221] = 20  # b_soc
    monkeypatch.setattr(capture, "make_connection", lambda args: conn)
    return conn


def _args(capture, tmp_path, *extra: str):
    args = capture.parse_args(["--host", "unit", "--retry-delay", "0", *extra])
    args.output = str(tmp_path / args.output)
    return args


@pytest.mark.asyncio
async def test_the_plan_is_the_one_the_library_polls(capture):
    assert await capture.read_plan("balco500") == BALCO500_PLAN


@pytest.mark.asyncio
async def test_a_capture_is_load_raw_format_with_fake_serials(
    capture, mock_conn, tmp_path
):
    args = _args(capture, tmp_path)

    assert await capture.run(args) == 0

    data = json.loads((tmp_path / "capture-balco500.json").read_text())
    assert list(data) == ["holding"]
    holding = {int(address): word for address, word in data["holding"].items()}
    assert len(holding) == sum(count for _, count in BALCO500_PLAN)
    assert [holding[50206 + i] for i in range(4)] == [1234, 0, 0, 0]
    assert [holding[51206 + i] for i in range(4)] == [1235, 0, 0, 0]
    assert [holding[53007 + i] for i in range(4)] == [1236, 0, 0, 0]
    assert not set(REAL_SERIAL) & set(holding.values())

    # The file loads back as a fixture and decodes to the fake serials.
    conn = MockModbusConnection()
    conn.for_unit(1).load_raw(data)
    device = get_device("balco500", conn.for_unit(1))
    await device.async_update(notify=False)
    assert (device.values["d_serial"], device.values["b_soc"]) == (1234, 20)

    report = json.loads((tmp_path / "capture-balco500-report.json").read_text())
    assert [r["result"] for r in report["blocks"]] == ["ok"] * len(BALCO500_PLAN)
    assert report["values"]["d_working_mode"] == "SelfConsumption"
    assert not {"d_serial", "b_serial", "d_iot_serial"} & set(report["values"])
    assert "unit" in report and "host" not in json.dumps(report)


@pytest.mark.asyncio
async def test_a_failing_block_is_retried_and_the_others_still_read(
    capture, mock_conn, tmp_path, monkeypatch
):
    unit = mock_conn.for_unit(1)
    read = unit.read_holding_registers
    failures = {57009: [ServerDeviceFailureError("exception code 4")]}

    async def flaky(address, count):
        if failures.get(address):
            raise failures[address].pop()
        return await read(address, count)

    monkeypatch.setattr(unit, "read_holding_registers", flaky)
    args = _args(capture, tmp_path)

    assert await capture.run(args) == 0

    report = json.loads((tmp_path / "capture-balco500-report.json").read_text())
    block = next(r for r in report["blocks"] if r["address"] == 57009)
    assert block["attempts"] == 2
    assert [error.split(":")[0] for error in block["errors"]] == [
        "ServerDeviceFailureError"
    ]


@pytest.mark.asyncio
async def test_a_block_that_never_answers_is_reported_not_fatal(
    capture, mock_conn, tmp_path
):
    mock_conn.for_unit(1).fail_read(57016, ModbusTimeoutError("no reply"))
    args = _args(capture, tmp_path, "--retries", "1")

    assert await capture.run(args) == 1

    data = json.loads((tmp_path / "capture-balco500.json").read_text())
    assert "57016" not in data["holding"] and "57020" in data["holding"]
    report = json.loads((tmp_path / "capture-balco500-report.json").read_text())
    block = next(r for r in report["blocks"] if r["address"] == 57016)
    assert (block["result"], block["attempts"]) == ("failed", 2)
    # Its fields are left out rather than shown as the mock's zeros.
    assert "b_soc_low" not in report["values"] and report["values"]["b_soc"] == 20


@pytest.mark.asyncio
async def test_an_illegal_address_is_not_retried(capture, mock_conn, tmp_path):
    mock_conn.for_unit(1).fail_read(57020, IllegalDataAddressError("exception code 2"))
    args = _args(capture, tmp_path)

    assert await capture.run(args) == 1

    report = json.loads((tmp_path / "capture-balco500-report.json").read_text())
    block = next(r for r in report["blocks"] if r["address"] == 57020)
    assert (block["result"], block["attempts"]) == ("failed", 1)


@pytest.mark.asyncio
async def test_unit_250_is_captured_in_its_own_file(capture, mock_conn, tmp_path):
    aggregate = mock_conn.for_unit(250)
    for offset, word in enumerate((1, 162, 18, 20, 99, 0, 0, 0)):
        aggregate.holding[51001 + offset] = word
    args = _args(capture, tmp_path, "--aggregate")

    assert await capture.run(args) == 0

    data = json.loads((tmp_path / "capture-balco500-unit250.json").read_text())
    assert data == {
        "holding": {
            str(51001 + i): w for i, w in enumerate((1, 162, 18, 20, 99, 0, 0, 0))
        }
    }
    report = json.loads((tmp_path / "capture-balco500-report.json").read_text())
    assert report["unit250"]["unit1_after"]["result"] == "ok"


@pytest.mark.asyncio
async def test_unit_250_stops_after_the_single_register(capture, mock_conn, tmp_path):
    mock_conn.for_unit(250).fail_read(
        51001, IllegalDataAddressError("exception code 2")
    )
    args = _args(capture, tmp_path, "--aggregate")

    assert await capture.run(args) == 0

    assert not (tmp_path / "capture-balco500-unit250.json").exists()
    report = json.loads((tmp_path / "capture-balco500-report.json").read_text())
    assert "block" not in report["unit250"]
    reads = [(e.address, e.count) for e in mock_conn.for_unit(250).read_events]
    assert reads == [(51001, 1)]


@pytest.mark.asyncio
async def test_watch_logs_decoded_values_and_raw_currents(capture, mock_conn, tmp_path):
    unit = mock_conn.for_unit(1)
    unit.holding[50237] = 2  # g_1_i_c raw
    unit.holding[50235] = 4903  # g_1_i_p
    args = _args(
        capture, tmp_path, "--watch", "0.025", "--interval", "0.5", "--label", "idle"
    )

    assert await capture.run(args) == 0

    data = json.loads((tmp_path / "capture-balco500-idle.json").read_text())
    assert (data["label"], len(data["reads"])) == ("idle", 3)
    first = data["reads"][0]
    assert first["raw"]["50237"] == 2
    assert first["values"]["g_1_i_p"] == 4903
    assert "d_serial" not in first["values"]


@pytest.mark.parametrize("device", ["ac500", "ep500p", "pa030", "fp"])
def test_aggregate_is_refused_outside_the_balco_pair(capture, device):
    with pytest.raises(SystemExit):
        capture.parse_args(["--host", "unit", "--device", device, "--aggregate"])


def test_an_unknown_profile_is_refused(capture):
    with pytest.raises(SystemExit):
        capture.parse_args(["--host", "unit", "--device", "balco999"])
