import pytest
from modbus_connection.exceptions import IllegalDataAddressError
from modbus_connection.mock import MockModbusConnection

from bluetti_modbus_lib.devices.ac200l import AC200L
from bluetti_modbus_lib.exceptions import BluettiModbusConnectionError


def _unit(*refused):
    unit = MockModbusConnection().for_unit(1)
    for start, end in AC200L.register_ranges:
        for address in range(start, end + 1):
            unit.holding[address] = 0
    for address in refused:
        unit.fail_read(address, IllegalDataAddressError(2))
    return unit


@pytest.mark.asyncio
async def test_the_grid_voltage_reads_in_whole_volts():
    # Read on an AC200PL (bluetti-registers#94): 207-220 V on a 230 V line,
    # in whole volts as on the AC240.
    unit = _unit()
    unit.holding[50236] = 215
    device = AC200L(unit)

    await device.async_update_with_retry()

    assert device.values["g_1_i_v"] == 215
    assert device.get_field("g_1_i_v").unit == "V"


@pytest.mark.asyncio
async def test_a_unit_without_the_grid_voltage_keeps_its_other_fields():
    # Only an AC200PL has read 50236: an AC200L that refuses it must not
    # lose its other readings.
    unit = _unit(50236)
    unit.holding[51004] = 80
    device = AC200L(unit)

    await device.async_update_with_retry()

    assert device.values["b_soc_total"] == 80
    assert "g_1_i_v" not in device.field_names()
    assert device.values.get("g_1_i_v") is None
    assert (50236, 1) not in device._build_plan().blocks["holding"]

    # Later polls read the rest without asking again.
    unit.holding[51004] = 79
    await device.async_update_with_retry()
    assert device.values["b_soc_total"] == 79


@pytest.mark.asyncio
async def test_another_refused_register_still_fails_the_read():
    unit = _unit(50236, 51004)
    device = AC200L(unit)

    with pytest.raises(BluettiModbusConnectionError):
        await device.async_update_with_retry()
