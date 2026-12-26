"""BluettiDevice.poll_blocks(): the blocks an update reads, one per request."""

import pytest
from modbus_connection.mock import MockModbusConnection

from bluetti_modbus_lib import get_device
from bluetti_modbus_lib.devices.balco500 import Balco500
from bluetti_modbus_lib.devices.ep2000 import EP2000
from bluetti_modbus_lib.devices.smeter import SMeter

PROFILES = [
    "ac200l",
    "ac240",
    "ac300",
    "ac500",
    "balco260",
    "balco500",
    "balcotrans",
    "ep2000",
    "ep500p",
    "fp",
    "pa030",
    "smeter",
]


@pytest.mark.parametrize("name", PROFILES)
@pytest.mark.asyncio
async def test_poll_blocks_are_the_requests_an_update_sends(name):
    unit = MockModbusConnection().for_unit(1)
    device = get_device(name, unit)
    assert device is not None
    for low, high in device.readable_ranges():
        for address in range(low, high + 1):
            unit.holding[address] = 0

    await device.async_update(notify=False)

    sent = tuple((event.address, event.count) for event in unit.read_events)
    assert device.poll_blocks() == sent, name


@pytest.mark.parametrize("name", PROFILES)
def test_each_block_is_a_read_read_registers_accepts(name):
    device = get_device(name)
    assert device is not None
    ranges = device.readable_ranges()
    for address, count in device.poll_blocks():
        assert 1 <= count <= device.max_span, (name, address)
        end = address + count - 1
        assert any(low <= address and end <= high for low, high in ranges), name


def test_balco500_reads_eleven_blocks():
    assert Balco500(None).poll_blocks() == (
        (50001, 31),
        (50200, 50),
        (50250, 22),
        (51002, 2),
        (51200, 25),
        (51234, 14),
        (53001, 12),
        (57001, 1),
        (57009, 2),
        (57016, 2),
        (57020, 1),
    )


@pytest.mark.parametrize("cls", [EP2000, SMeter])
def test_blocks_split_runs_longer_than_one_read(cls):
    # Their readable ranges are longer than max_span; the blocks are not.
    device = cls(None)
    runs = device.readable_ranges()
    assert any(high - low + 1 > device.max_span for low, high in runs)
    assert len(device.poll_blocks()) > len(runs)
