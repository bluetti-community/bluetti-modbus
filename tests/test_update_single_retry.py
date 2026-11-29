import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from modbus_connection.exceptions import (
    AcknowledgeError,
    ClientClosedError,
    IllegalDataAddressError,
    ModbusConnectionError,
    ModbusError,
    ModbusProtocolError,
    ModbusTimeoutError,
    ServerDeviceBusyError,
)
from modbus_connection.mock import MockModbusConnection

from bluetti_modbus_lib import battery_pack_component
from bluetti_modbus_lib.devices.balco260 import Balco260
from bluetti_modbus_lib.exceptions import BluettiModbusConnectionError


def _wrapped(cause: Exception) -> BluettiModbusConnectionError:
    err = BluettiModbusConnectionError(str(cause))
    err.__cause__ = cause
    return err


def _corrupted() -> BluettiModbusConnectionError:
    return _wrapped(
        ModbusProtocolError(
            "Expected response to start with function code and byte count"
        )
    )


def _dropped() -> BluettiModbusConnectionError:
    return _wrapped(
        ModbusConnectionError("Connection lost before response was received.")
    )


def _device_with(*side_effect):
    connection = MockModbusConnection()
    device = Balco260(connection.for_unit(1))
    device.async_update = AsyncMock(side_effect=list(side_effect))  # type: ignore[method-assign]
    return device, connection


def _shared_connection_with_a_silent_pack():
    # The power station at unit 1 and a counted BC260 pack at 41 that does
    # not answer, on one connection - what Home Assistant polls.
    connection = MockModbusConnection()
    station_unit = connection.for_unit(1)
    for address in range(50001, 57021):
        station_unit.holding[address] = 0
    pack_unit = connection.for_unit(41)
    pack_unit.fail_requests(ModbusTimeoutError("no response"))
    return connection, Balco260(station_unit), battery_pack_component(pack_unit)


# 1. A busy reply is retried once.


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [AcknowledgeError(5), ServerDeviceBusyError(6)])
async def test_a_busy_reply_is_retried_once(busy):
    device, _ = _device_with(busy, None)

    await device.async_update_with_single_retry()

    assert device.async_update.await_count == 2


@pytest.mark.asyncio
async def test_a_reply_still_busy_after_the_retry_is_raised_bare():
    device, _ = _device_with(AcknowledgeError(5), ServerDeviceBusyError(6))

    with pytest.raises(ServerDeviceBusyError):
        await device.async_update_with_single_retry()

    assert device.async_update.await_count == 2


# 2. A transient failure is retried once.


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transient",
    [
        _corrupted(),
        _dropped(),
        _wrapped(ClientClosedError("client closed")),
    ],
)
async def test_a_transient_failure_is_retried_once(transient):
    device, _ = _device_with(transient, None)

    await device.async_update_with_single_retry()

    assert device.async_update.await_count == 2


@pytest.mark.asyncio
async def test_a_second_transient_failure_is_raised_as_it_came():
    first, second = _corrupted(), _dropped()
    device, _ = _device_with(first, second)

    with pytest.raises(BluettiModbusConnectionError) as exc_info:
        await device.async_update_with_single_retry()

    assert device.async_update.await_count == 2
    assert exc_info.value is second
    assert isinstance(exc_info.value.__cause__, ModbusConnectionError)


# 3. A timeout is not retried.


@pytest.mark.asyncio
async def test_a_request_timeout_is_not_retried():
    timed_out = _wrapped(ModbusTimeoutError("no response"))
    device, _ = _device_with(timed_out, None)

    with pytest.raises(BluettiModbusConnectionError) as exc_info:
        await device.async_update_with_single_retry()

    assert device.async_update.await_count == 1
    assert exc_info.value is timed_out


@pytest.mark.asyncio
async def test_the_budget_of_the_whole_read_expiring_is_not_retried():
    # _async_update_with_timeout wraps the plain TimeoutError its own 30 s
    # budget raises; that is no more worth a retry than a request timeout.
    device, _ = _device_with(TimeoutError(), None)

    with pytest.raises(BluettiModbusConnectionError) as exc_info:
        await device.async_update_with_single_retry()

    assert device.async_update.await_count == 1
    assert type(exc_info.value.__cause__) is TimeoutError


@pytest.mark.asyncio
async def test_each_attempt_keeps_the_30_s_budget():
    device, _ = _device_with(None)

    with patch(
        "bluetti_modbus_lib.base_devices.bluetti_device.asyncio.timeout",
        wraps=asyncio.timeout,
    ) as timeout:
        await device.async_update_with_single_retry()

    timeout.assert_called_once_with(30)


@pytest.mark.asyncio
async def test_a_timeout_after_a_retry_is_raised():
    timed_out = _wrapped(ModbusTimeoutError("no response"))
    device, _ = _device_with(_corrupted(), timed_out)

    with pytest.raises(BluettiModbusConnectionError) as exc_info:
        await device.async_update_with_single_retry()

    assert device.async_update.await_count == 2
    assert exc_info.value is timed_out


# 4. At most one retry in total.


@pytest.mark.asyncio
async def test_a_busy_reply_then_a_transient_failure_is_not_retried_again():
    device, _ = _device_with(AcknowledgeError(5), _corrupted(), None)

    with pytest.raises(BluettiModbusConnectionError) as exc_info:
        await device.async_update_with_single_retry()

    assert device.async_update.await_count == 2
    assert isinstance(exc_info.value.__cause__, ModbusProtocolError)


@pytest.mark.asyncio
async def test_a_transient_failure_then_a_busy_reply_is_not_retried_again():
    device, _ = _device_with(_dropped(), AcknowledgeError(5), None)

    with pytest.raises(AcknowledgeError):
        await device.async_update_with_single_retry()

    assert device.async_update.await_count == 2


# 5. The connection is never disconnected.


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failures",
    [
        [_corrupted(), _corrupted()],
        [_dropped(), _dropped()],
        [_wrapped(ModbusTimeoutError("no response"))],
        [AcknowledgeError(5), AcknowledgeError(5)],
        [_wrapped(IllegalDataAddressError(2))],
    ],
)
async def test_the_connection_is_never_disconnected(failures):
    device, _ = _device_with(*failures)

    with (
        patch.object(device.modbus_unit, "disconnect", AsyncMock()) as disconnect,
        pytest.raises(ModbusError),
    ):
        await device.async_update_with_single_retry()

    disconnect.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_silent_pack_costs_one_attempt_and_leaves_the_connection_open():
    connection, station, pack = _shared_connection_with_a_silent_pack()
    await station.async_update_with_single_retry()
    pack_unit = pack.modbus_unit

    with pytest.raises(BluettiModbusConnectionError) as exc_info:
        await pack.async_update_with_single_retry()

    assert isinstance(exc_info.value.__cause__, ModbusTimeoutError)
    assert len(pack_unit.read_events) == 1
    assert connection.connected
    # The power station keeps reading on the same link.
    station_unit = station.modbus_unit
    reads_before = len(station_unit.read_events)
    await station.async_update_with_single_retry()
    assert connection.connected
    assert len(station_unit.read_events) > reads_before


@pytest.mark.asyncio
async def test_async_update_with_retry_on_a_silent_pack_still_retries_and_disconnects():
    # The default behaviour, unchanged: three attempts, then the shared
    # connection dropped - what async_update_with_single_retry avoids.
    connection, station, pack = _shared_connection_with_a_silent_pack()
    await station.async_update_with_retry()
    pack_unit = pack.modbus_unit

    with pytest.raises(BluettiModbusConnectionError):
        await pack.async_update_with_retry()

    assert len(pack_unit.read_events) == 3
    assert not connection.connected


# 6. Failures are raised as today.


@pytest.mark.asyncio
async def test_a_non_transient_error_is_wrapped_and_not_retried():
    device, _ = _device_with(IllegalDataAddressError(2), None)

    with pytest.raises(BluettiModbusConnectionError) as exc_info:
        await device.async_update_with_single_retry()

    assert device.async_update.await_count == 1
    assert isinstance(exc_info.value, ModbusError)
    assert isinstance(exc_info.value.__cause__, IllegalDataAddressError)


@pytest.mark.asyncio
async def test_an_error_through_the_real_async_update_is_wrapped_once():
    device = Balco260(MockModbusConnection().for_unit(1))

    with (
        patch(
            "modbus_connection.model.Component.async_update",
            AsyncMock(side_effect=ModbusTimeoutError("no response")),
        ) as update,
        pytest.raises(BluettiModbusConnectionError) as exc_info,
    ):
        await device.async_update_with_single_retry()

    assert update.await_count == 1
    assert isinstance(exc_info.value.__cause__, ModbusTimeoutError)


# 7. Optional fields a firmware refuses are still dropped.


@pytest.mark.asyncio
async def test_a_firmware_without_the_working_mode_keeps_its_other_fields():
    unit = MockModbusConnection().for_unit(1)
    for address in range(50001, 57021):
        unit.holding[address] = 0
    unit.holding[57016] = 20
    unit.fail_read(57020, IllegalDataAddressError(2))
    device = Balco260(unit)

    await device.async_update_with_single_retry()

    assert device.values["b_soc_low"] == 20
    assert "d_working_mode" not in device.field_names()
