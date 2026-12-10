"""Concurrency and failure-safety tests for the controller worker."""

from __future__ import annotations

import asyncio
from unittest.mock import Mock

import pytest
from pybecker.becker import Becker, BeckerCommandError, _BeckerWorker
from pybecker.becker_helper import BeckerConnectionError
from pybecker.database import Database


def _unit_increment(filename, unit=2) -> int:
    with Database(str(filename)) as database:
        return database.get_unit(unit).increment


def test_train_writes_upstream_pairing_cycles_with_durable_counters(tmp_path, monkeypatch) -> None:
    """Upstream PR #79 requires two press/hold/release cycles, 300 ms apart."""
    filename = tmp_path / "centronic-stick.db"
    worker = _BeckerWorker("loop://", str(filename))
    connection = Mock()
    worker._connection = connection
    worker._first_send_pending = False
    elapsed = 0.0
    frames = []

    def sleep(delay):
        nonlocal elapsed
        elapsed += delay

    def write(packet):
        # A separate connection must see the entire reservation before frame 1.
        assert _unit_increment(filename) == 6
        frames.append((packet[1:-1].decode("ascii"), elapsed))

    connection.write.side_effect = write
    monkeypatch.setattr("pybecker.becker.time.sleep", sleep)
    with Database(str(filename)) as database:
        worker._database = database
        worker._send(2, 3, "TRAIN", False)

    assert [int(frame[38:40], 16) for frame, _ in frames] == [0x80, 0x81, 0, 0x80, 0x81, 0]
    assert [int(frame[14:18], 16) for frame, _ in frames] == list(range(6))
    assert all(frame[24:29] == "1737C" and frame[34:36] == "03" for frame, _ in frames)
    assert [when for _, when in frames] == pytest.approx([0, 0.3, 0.6, 0.9, 1.2, 1.5])


@pytest.mark.parametrize("failed_frame", [0, 2, 5])
def test_partial_train_never_reuses_reserved_counters(tmp_path, monkeypatch, failed_frame) -> None:
    """An ambiguous failure consumes all six counters and never retries TRAIN."""
    filename = tmp_path / "centronic-stick.db"
    worker = _BeckerWorker("loop://", str(filename))
    connection = Mock()
    worker._connection = connection
    worker._first_send_pending = False
    monkeypatch.setattr("pybecker.becker.time.sleep", lambda _delay: None)
    recreate = Mock()
    monkeypatch.setattr(worker, "_recreate_connection", recreate)
    connection.write.side_effect = [None] * failed_frame + [
        BeckerConnectionError("ambiguous TRAIN write")
    ]

    with Database(str(filename)) as database:
        worker._database = database
        with pytest.raises(BeckerConnectionError, match="ambiguous TRAIN"):
            worker._send(2, 3, "TRAIN", False)
        assert connection.write.call_count == failed_frame + 1
        assert _unit_increment(filename) == 6
        recreate.assert_called_once()

        connection.write.reset_mock(side_effect=True)
        worker._send(2, 3, "UP", False)
        packet = connection.write.call_args.args[0][1:-1].decode("ascii")
        assert int(packet[14:18], 16) == 6
        assert int(packet[38:40], 16) == 0x20

    assert _unit_increment(filename) == 7


def test_train_dry_run_does_not_send_or_configure_unit(tmp_path) -> None:
    """Protocol preview must not transmit or mutate sender state."""
    filename = tmp_path / "centronic-stick.db"
    worker = _BeckerWorker("loop://", str(filename))
    connection = Mock()
    worker._connection = connection
    with Database(str(filename)) as database:
        worker._database = database
        worker._send(2, 3, "TRAIN", True)
        assert database.get_unit(2).increment == 0
        assert not database.get_unit(2).configured
    connection.open.assert_not_called()
    connection.write.assert_not_called()


def test_train_reserves_six_counters_and_serializes_commands(tmp_path) -> None:
    filename = tmp_path / "centronic-stick.db"

    async def exercise() -> None:
        controller = Becker(device_name="loop://", db_filename=str(filename))
        try:
            await controller.pair("2:3")
            await asyncio.gather(*(controller.move_up("2:3") for _ in range(12)))
        finally:
            controller.close()

    asyncio.run(exercise())
    # Six TRAIN counters and twelve unique UP counters were reserved.
    assert _unit_increment(filename) == 18


def test_first_real_send_recreates_serial_connection_once(tmp_path) -> None:
    """Cold-start recovery refreshes pySerial before reserving the first counter."""
    filename = tmp_path / "centronic-stick.db"

    async def exercise() -> None:
        controller = Becker(device_name="loop://", db_filename=str(filename))
        try:
            initial_connection = controller._worker._connection
            await controller.pair("2:3")
            refreshed_connection = controller._worker._connection
            assert refreshed_connection is not initial_connection

            await controller.move_up("2:3")
            assert controller._worker._connection is refreshed_connection
        finally:
            controller.close()

    asyncio.run(exercise())
    assert _unit_increment(filename) == 7


def test_unknown_commands_and_channels_are_rejected(tmp_path) -> None:
    filename = tmp_path / "centronic-stick.db"

    async def exercise() -> None:
        controller = Becker(device_name="loop://", db_filename=str(filename))
        try:
            with pytest.raises(BeckerCommandError, match="Unsupported"):
                await controller.send("1:1", "RESET")
            with pytest.raises(BeckerCommandError, match="Channel"):
                await controller.send("2:8", "UP")
        finally:
            controller.close()

    asyncio.run(exercise())
    assert _unit_increment(filename, unit=1) == 0


def test_ambiguous_write_failure_consumes_counter(tmp_path) -> None:
    filename = tmp_path / "centronic-stick.db"

    async def exercise() -> None:
        controller = Becker(device_name="loop://", db_filename=str(filename))
        try:
            await controller.pair("2:3")
            old_connection = controller._worker._connection

            def fail_write(_packet: bytes) -> None:
                raise BeckerConnectionError("simulated ambiguous write")

            controller._worker._connection.write = fail_write  # type: ignore[method-assign]
            with pytest.raises(BeckerConnectionError, match="ambiguous"):
                await controller.move_up("2:3")
            assert controller._worker._connection is not old_connection
        finally:
            controller.close()

    asyncio.run(exercise())
    # TRAIN used counters 0-5. The failed UP reserved counter 6 and must not reuse it.
    assert _unit_increment(filename) == 7
