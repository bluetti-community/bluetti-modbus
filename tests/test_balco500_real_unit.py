"""The Balco 500 profile against registers read on a real unit.

tests/fixtures/balco500_raw.json is every block of the profile read at unit
1 (script/raw_capture.py, serials replaced by 1234/1235/1236), idle on the
grid at SOC 20 %; balco500_unit250_raw.json is the pack summary the same unit
answered at AGGREGATE_SLAVE_ID (bluetti-registers#68).
"""

import json
from pathlib import Path

import pytest
from modbus_connection.mock import MockModbusConnection

from bluetti_modbus_lib import AGGREGATE_SLAVE_ID, BalcoWorkingMode
from bluetti_modbus_lib.devices.balco500 import Balco500
from bluetti_modbus_lib.devices.battery_pack import aggregate_pack_summary_component

FIXTURES = Path(__file__).parent / "fixtures"

# Read charging and discharging next to the BLUETTI app: 0 throughout, one
# estimate in both time fields, Idle in both directions, the inverter's
# current under the grid and AC output names (bluetti-registers#95).
LEFT_OUT = {
    "d_num_battery_packs",
    "b_soc_total",
    "b_soh_total",
    "b_status",
    "b_time_to_full_total",
    "b_time_to_empty_total",
    "b_time_to_full",
    "b_time_to_empty",
    "g_1_i_c",
    "ac_1_o_c",
    "g_i_p_local",
    "ac_o_p_local",
    "g_i_e_local",
    "ac_o_e_local",
    "d_self_consumption",
}


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_the_fields_the_unit_does_not_serve_are_left_out():
    names = set(Balco500(None).field_names())
    assert not LEFT_OUT & names
    assert {"b_v_total", "b_c_total", "d_inverter_1_c", "d_phase_count"} <= names


def test_the_capture_covers_every_block_the_profile_reads():
    holding = {int(a) for a in _load("balco500_raw.json")["holding"]}
    for start, count in Balco500(None)._build_plan().blocks["holding"]:
        assert set(range(start, start + count)) <= holding


@pytest.mark.asyncio
async def test_the_capture_decodes_to_what_the_unit_showed():
    unit = MockModbusConnection().for_unit(1)
    unit.load_raw(_load("balco500_raw.json"))
    device = Balco500(unit)

    await device.async_update_with_retry()
    values = device.values

    assert not LEFT_OUT & set(values)
    assert values["d_inverter_type"] == "Balco500"
    assert values["d_serial"] == 1234
    assert values["d_ver_dsp"] == "50032.01.18"
    assert values["b_ver_1"] == "50018.01.18"
    assert values["d_iot_ver"] == "50013.02.15"
    assert values["g_1_i_p"] == 584
    assert values["ac_1_o_p"] == 584
    assert values["d_inverter_1_p"] == -4
    assert values["d_inverter_1_c"] == pytest.approx(0.1)
    assert values["d_phase_count"] == 3
    assert values["b_v_total"] == pytest.approx(16.2)
    assert values["b_c_total"] == pytest.approx(1.1)
    assert values["b_soc"] == 20
    assert values["b_soh"] == 99
    assert values["b_t_avg"] == pytest.approx(17.0)
    assert values["b_soc_low"] == 20
    assert values["b_soc_high"] == 100
    assert values["d_working_mode"] == BalcoWorkingMode.SelfConsumption


@pytest.mark.asyncio
async def test_the_unit_answers_the_pack_summary_at_the_aggregate_unit():
    unit = MockModbusConnection().for_unit(AGGREGATE_SLAVE_ID)
    unit.load_raw(_load("balco500_unit250_raw.json"))
    summary = aggregate_pack_summary_component(unit)

    await summary.async_update_with_retry()

    assert summary.values["d_num_battery_packs"] == 1
    assert summary.values["b_soc_total"] == 20
    assert summary.values["b_soh_total"] == 99
    assert summary.values["b_v_total"] == pytest.approx(16.3)
