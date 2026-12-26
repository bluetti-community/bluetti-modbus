#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = ["bluetti-modbus[cli]>=0.81.0"]
# ///
"""Capture a device's register blocks as a test fixture, or log its values.

capture (the default): reads every block the library polls for --device,
one request per block, as the library itself reads them. A block the
device answers with a failure or busy code (Modbus exception 4, 5 or 6),
or leaves unanswered, is retried up to --retries times; one block that
still fails does not stop the run. Writes three files:

- <output>.json: the words in modbus_connection's load_raw() format,
  {"holding": {"<address>": <word>}}, every serial register replaced by
  a fake serial (d_serial 1234, b_serial 1235, d_iot_serial 1236), so the
  file can be published and loaded as a fixture as it is;
- <output>-report.json: each block's address, count, attempts and result,
  and the values the library decodes from the capture, serials left out;
- <output>-unit250.json, with --aggregate: the Pack Summary block
  (51001-51008) read at unit 250, which a Balco 260 answers with its pack
  totals. A single register is read there first; the block only if that
  answers. Balco 260 and Balco 500 only.

watch (--watch MINUTES): the same block reads every --interval seconds,
decoded by the library, one line per read on the console and every read
in <output>-<label>.json - for a same-moment comparison with the BLUETTI
app while the unit charges, discharges or carries a known load. The raw
words of the current registers are kept next to the decoded values.

Nothing here writes to the device. No file holds the device's address.

Before a run: disable the BLUETTI Modbus entry in Home Assistant, restart
Home Assistant (disabling alone can leave its connection open), and stop
anything else that polls the device. Re-enable the entry afterwards.

    uv run raw_capture.py --host 192.168.1.50 --device balco500
    uv run raw_capture.py --host 192.168.1.50 --device balco500 --aggregate
    uv run raw_capture.py --host 192.168.1.50 --device balco500 --watch 10 --label charging
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import UTC, datetime
from enum import Enum, IntFlag
from pathlib import Path
from typing import Any

from modbus_connection import ModbusTcpParams
from modbus_connection.exceptions import (
    AcknowledgeError,
    ModbusConnectionError,
    ModbusError,
    ModbusProtocolError,
    ModbusTimeoutError,
    ServerDeviceBusyError,
    ServerDeviceFailureError,
)
from modbus_connection.mock import MockModbusConnection

from bluetti_modbus_lib import get_device

AGGREGATE_UNIT = 250
AGGREGATE_BLOCK = (51001, 8)
AGGREGATE_DEVICES = frozenset({"balco260", "balco500"})
LIVENESS_ADDRESS = 50001

FAKE_SERIALS = {"d_serial": 1234, "b_serial": 1235, "d_iot_serial": 1236}

# Raw words kept next to the decoded values in a watch read: the current
# registers, whose scale is what a same-moment comparison checks.
RAW_KEPT = (50237, 50247, 50258, 51003, 51220)

# A device answering one of these is expected to answer a later try.
RETRYABLE = (ServerDeviceFailureError, AcknowledgeError, ServerDeviceBusyError)
# These drop the link: it is re-opened before the next try.
LINK_ERRORS = (ModbusTimeoutError, ModbusConnectionError, ModbusProtocolError)


def make_connection(args: argparse.Namespace) -> Any:
    """The real link; tests swap this for a MockModbusConnection."""
    from modbus_connection.tmodbus import ModbusConnection

    return ModbusConnection(
        ModbusTcpParams(host=args.host, port=args.port),
        timeout=args.timeout,
        message_spacing=args.delay,
    )


def profile_device(profile: str, unit: Any = None) -> Any:
    """The library's device for this profile id; parse_args() refused unknown ids."""
    device = get_device(profile, unit)
    if device is None:
        raise ValueError(f"unknown device profile {profile!r}")
    return device


def is_serial(name: str) -> bool:
    return name in FAKE_SERIALS or name.endswith("_b_serial")


def serial_words(device: Any) -> dict[int, int]:
    """Fake words for every serial register, low word first."""
    words: dict[int, int] = {}
    for name in device.field_names():
        if not is_serial(name):
            continue
        field = device.get_field(name)
        fake = FAKE_SERIALS.get(name, 1237)
        for offset in range(field.count):
            words[field.address + offset] = fake if offset == 0 else 0
    return words


async def read_plan(profile: str) -> list[tuple[int, int]]:
    """The blocks the library reads for this profile, in order.

    Taken from a poll against an all-zero mock rather than rebuilt here,
    so it is the library's own plan for the installed version.
    """
    conn = MockModbusConnection()
    unit = conn.for_unit(1)
    device = profile_device(profile, conn.for_unit(1))
    for low, high in device.readable_ranges():
        for address in range(low, high + 1):
            unit.holding[address] = 0
    # Zeros the library cannot map (a working mode of 0) would warn here.
    logging.disable(logging.WARNING)
    try:
        await device.async_update(notify=False)
    finally:
        logging.disable(logging.NOTSET)
    return [(event.address, event.count) for event in unit.read_events]


async def decoded_values(profile: str, words: dict[int, int]) -> dict[str, Any]:
    """The library's decode of these words, through a mock unit.

    Serials are left out, and so is any field a failed block should have
    carried: the mock would read its words as 0.
    """
    conn = MockModbusConnection()
    holding: dict[int | str, int | bool] = {a: w for a, w in words.items()}
    conn.for_unit(1).load_raw({"holding": holding})
    device = profile_device(profile, conn.for_unit(1))
    await device.async_update(notify=False)
    values = {}
    for name, value in device.values.items():
        field = device.get_field(name)
        span = range(field.address, field.address + field.count) if field else ()
        if not is_serial(name) and all(address in words for address in span):
            values[name] = plain(value)
    return values


def plain(value: Any) -> Any:
    """A decoded value as JSON can hold it."""
    if isinstance(value, IntFlag):
        return [member.name for member in type(value) if member and member in value]
    if isinstance(value, Enum):
        return value.name
    return value


class Reader:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.conn = make_connection(args)

    async def open(self) -> None:
        await self.conn.connect()

    async def close(self) -> None:
        try:
            await self.conn.disconnect()
        except ModbusError:
            pass

    async def reopen(self) -> None:
        await self.close()
        await asyncio.sleep(self.args.retry_delay)
        try:
            await self.conn.connect()
        except ModbusError:
            pass

    async def read_block(
        self, address: int, count: int, unit_id: int
    ) -> tuple[list[int] | None, dict[str, Any]]:
        """One block, retried; the words (None if it never answered) and a record."""
        record: dict[str, Any] = {"address": address, "count": count, "unit": unit_id}
        errors: list[str] = []
        unit = self.conn.for_unit(unit_id)
        for attempt in range(1, self.args.retries + 2):
            try:
                words = await unit.read_holding_registers(address, count)
            except RETRYABLE as err:
                errors.append(f"{type(err).__name__}: {err}")
                await asyncio.sleep(self.args.retry_delay)
            except LINK_ERRORS as err:
                errors.append(f"{type(err).__name__}: {err}")
                await self.reopen()
            except ModbusError as err:
                errors.append(f"{type(err).__name__}: {err}")
                break
            else:
                record.update(attempts=attempt, result="ok", errors=errors)
                return list(words), record
        record.update(attempts=len(errors), result="failed", errors=errors)
        return None, record

    async def read_all(
        self, plan: list[tuple[int, int]]
    ) -> tuple[dict[int, int], list[dict[str, Any]]]:
        words: dict[int, int] = {}
        records = []
        for address, count in plan:
            block, record = await self.read_block(address, count, self.args.unit)
            records.append(record)
            if block is not None:
                words.update(zip(range(address, address + count), block, strict=True))
        return words, records


def load_raw_file(words: dict[int, int]) -> dict[str, dict[str, int]]:
    return {"holding": {str(address): words[address] for address in sorted(words)}}


def write_json(path: Path, data: Any, *, quiet: bool = False) -> None:
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    if not quiet:
        print(f"  wrote {path}")


async def capture(args: argparse.Namespace, reader: Reader) -> int:
    plan = await read_plan(args.device)
    print(f"capture: {len(plan)} blocks at unit {args.unit}")
    words, records = await reader.read_all(plan)
    for record in records:
        tries = f", {record['attempts']} tries" if record["attempts"] != 1 else ""
        print(f"  {record['address']} x{record['count']}: {record['result']}{tries}")
        for error in record["errors"]:
            print(f"      {error}")
    fakes = serial_words(profile_device(args.device))
    words.update({a: w for a, w in fakes.items() if a in words})
    out = Path(args.output)
    write_json(Path(f"{out}.json"), load_raw_file(words))
    report: dict[str, Any] = {
        "device": args.device,
        "captured_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "unit": args.unit,
        "blocks": records,
        "values": await decoded_values(args.device, words) if words else {},
    }
    failed = [r for r in records if r["result"] != "ok"]
    if args.aggregate:
        report["unit250"] = await aggregate(args, reader, out)
    write_json(Path(f"{out}-report.json"), report)
    return 1 if failed or not words else 0


async def aggregate(
    args: argparse.Namespace, reader: Reader, out: Path
) -> dict[str, Any]:
    """The Pack Summary block at unit 250, after a single-register check there."""
    address, count = AGGREGATE_BLOCK
    print(f"unit {AGGREGATE_UNIT}: register {address} first")
    single, record = await reader.read_block(address, 1, AGGREGATE_UNIT)
    result: dict[str, Any] = {"single": record}
    if single is not None:
        block, record = await reader.read_block(address, count, AGGREGATE_UNIT)
        result["block"] = record
        if block is not None:
            words = dict(zip(range(address, address + count), block, strict=True))
            write_json(Path(f"{out}-unit250.json"), load_raw_file(words))
            result["words"] = {str(a): w for a, w in words.items()}
    alive, record = await reader.read_block(LIVENESS_ADDRESS, 1, args.unit)
    result["unit1_after"] = record
    print(f"  unit {AGGREGATE_UNIT}: {'answered' if 'words' in result else 'no block'}")
    if alive is None:
        print(
            f"  unit {args.unit} no longer answers: power-cycle the device if it does not "
            "come back within a few minutes"
        )
    return result


def watch_line(values: dict[str, Any], raw: dict[int, int]) -> str:
    v = values.get
    local = [n for n in values if n.endswith("_local") and v(n)]
    return (
        f"inv {v('d_inverter_status')} {v('d_inverter_total')} W | "
        f"bat {v('b_status')} {v('b_soc')}% {v('b_c_total')} A tot, b_c raw {raw.get(51220)} | "
        f"full {v('b_time_to_full')} empty {v('b_time_to_empty')} min | "
        f"g1 {v('g_1_i_p')} W {v('g_1_i_v')} V raw {raw.get(50237)} | "
        f"ac1 {v('ac_1_o_p')} W raw {raw.get(50247)} | "
        f"inv1 {v('d_inverter_1_p')} W raw {raw.get(50258)} | "
        f"phases {v('d_phase_count')}/{v('ac_phase_count')}/{v('d_inverter_phase_count')} | "
        f"local {local or 0} self {v('d_self_consumption')} | warn {v('d_inverter_warning')}"
    )


async def watch(args: argparse.Namespace, reader: Reader) -> int:
    plan = await read_plan(args.device)
    reads = max(1, int(args.watch * 60 // args.interval))
    path = Path(f"{args.output}-{args.label}.json")
    samples: list[dict[str, Any]] = []
    print(f"watch: {reads} reads, every {args.interval}s, label {args.label!r}")
    for index in range(reads):
        started = asyncio.get_running_loop().time()
        words, records = await reader.read_all(plan)
        sample: dict[str, Any] = {"at": datetime.now(UTC).isoformat(timespec="seconds")}
        failed = [
            f"{r['address']}x{r['count']}" for r in records if r["result"] != "ok"
        ]
        if failed:
            sample["failed_blocks"] = failed
        if words:
            sample["values"] = await decoded_values(args.device, words)
            sample["raw"] = {str(a): words[a] for a in RAW_KEPT if a in words}
            print(f"{sample['at'][11:19]} {watch_line(sample['values'], words)}")
        else:
            print(f"{sample['at'][11:19]} no block answered")
        samples.append(sample)
        write_json(
            path,
            {"device": args.device, "label": args.label, "reads": samples},
            quiet=True,
        )
        if index + 1 < reads:
            elapsed = asyncio.get_running_loop().time() - started
            await asyncio.sleep(max(0.0, args.interval - elapsed))
    print(f"  wrote {path}")
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, default=502)
    parser.add_argument("--device", default="balco500", help="library profile id")
    parser.add_argument("--unit", type=int, default=1)
    parser.add_argument("--output", help="file name prefix (default: capture-<device>)")
    parser.add_argument("--retries", type=int, default=3)
    parser.add_argument("--retry-delay", type=float, default=2.0)
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument(
        "--delay", type=float, default=0.2, help="seconds between requests"
    )
    parser.add_argument(
        "--aggregate",
        action="store_true",
        help=f"also read the Pack Summary block at unit {AGGREGATE_UNIT}",
    )
    parser.add_argument("--watch", type=float, metavar="MINUTES")
    parser.add_argument("--interval", type=float, default=15.0)
    parser.add_argument("--label", default="watch")
    args = parser.parse_args(argv)
    args.output = args.output or f"capture-{args.device}"
    if args.aggregate and args.device not in AGGREGATE_DEVICES:
        parser.error(f"--aggregate is for {', '.join(sorted(AGGREGATE_DEVICES))} only")
    if args.aggregate and args.watch:
        parser.error("--aggregate goes with a capture, not --watch")
    if get_device(args.device) is None:
        parser.error(f"unknown device profile {args.device!r}")
    return args


async def run(args: argparse.Namespace) -> int:
    reader = Reader(args)
    try:
        await reader.open()
    except ModbusError as err:
        print(f"could not connect: {type(err).__name__}: {err}")
        return 2
    try:
        return await (watch(args, reader) if args.watch else capture(args, reader))
    finally:
        await reader.close()


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(run(parse_args(sys.argv[1:] if argv is None else argv)))


if __name__ == "__main__":
    sys.exit(main())
