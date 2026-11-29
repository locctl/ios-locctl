from __future__ import annotations

import asyncio
import struct
import unittest
from unittest.mock import Mock, patch

from config import make_speed_profile
from core.device_manager import DeviceManager, _ActiveConnection
from core.route_planner import RoutePlan
from core.simulation_engine import SimulationEngine
from models.schemas import Coordinate, MovementMode, NavigateRequest
from services.interpolator import RouteInterpolator
from services.location_service import DeviceLostError, DvtLocationService, LegacyLocationService


class FakeLocationService:
    def __init__(self) -> None:
        self.set_calls: list[tuple[float, float]] = []
        self.clear_calls = 0
        self.close_calls = 0

    async def set(self, lat: float, lng: float) -> None:
        self.set_calls.append((lat, lng))

    async def clear(self) -> None:
        self.clear_calls += 1

    async def close(self) -> None:
        self.close_calls += 1


class FakeLegacyChannel:
    def __init__(self) -> None:
        self.payloads: list[bytes] = []
        self.closed = False

    async def sendall(self, payload: bytes) -> None:
        self.payloads.append(payload)

    async def close(self) -> None:
        self.closed = True


class FakeLegacyLockdown:
    def __init__(self) -> None:
        self.channels: list[FakeLegacyChannel] = []

    async def start_lockdown_developer_service(self, name: str):
        self.service_name = name
        channel = FakeLegacyChannel()
        self.channels.append(channel)
        return channel


class FakeStreamWriter:
    def __init__(self) -> None:
        self.writes: list[bytes] = []
        self.closed = False

    def write(self, value: bytes) -> None:
        self.writes.append(value)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


class FakeProcess:
    def __init__(self) -> None:
        self.stdin = FakeStreamWriter()
        self.waited = False
        self.terminated = False

    async def wait(self) -> int:
        self.waited = True
        return 0

    def terminate(self) -> None:
        self.terminated = True


class FakeClosable:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class FakeContext:
    def __init__(self) -> None:
        self.closed = False

    async def __aexit__(self, *_args) -> None:
        self.closed = True


class SimulationRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_route_device_loss_reaches_connection_cleanup(self):
        class LostLocationService(FakeLocationService):
            async def set(self, _lat: float, _lng: float) -> None:
                raise DeviceLostError("USB unplugged during route")

        cleanup_errors: list[Exception] = []

        async def cleanup(exc: Exception):
            cleanup_errors.append(exc)

        engine = SimulationEngine(LostLocationService(), on_device_lost=cleanup)
        start = Coordinate(lat=25.0, lng=121.0)
        end = Coordinate(lat=25.01, lng=121.01)
        engine.current_position = start

        task = engine.start_background(
            engine._run_handler(
                engine._move_along_route(
                    [start, end], make_speed_profile(5.0)
                ),
                "Route regression",
            )
        )
        await task

        self.assertEqual(len(cleanup_errors), 1)
        self.assertIsInstance(cleanup_errors[0], DeviceLostError)

    async def test_background_device_loss_runs_connection_cleanup(self):
        cleanup_errors: list[Exception] = []

        async def cleanup(exc: Exception):
            cleanup_errors.append(exc)

        engine = SimulationEngine(FakeLocationService(), on_device_lost=cleanup)

        async def fail_with_device_loss():
            raise DeviceLostError("USB unplugged")

        task = engine.start_background(
            engine._run_handler(fail_with_device_loss(), "Regression")
        )
        await task

        self.assertEqual(len(cleanup_errors), 1)
        self.assertIsInstance(cleanup_errors[0], DeviceLostError)
        self.assertEqual(engine.state.value, "disconnected")

    async def test_disconnect_cleanup_forgets_cached_position(self):
        from main import AppState

        class FakeEngine:
            stopped = False

            async def stop(self):
                self.stopped = True

        state = object.__new__(AppState)
        state._engine_lock = asyncio.Lock()
        state.simulation_engine = FakeEngine()
        state.clear_last_position = Mock()
        state.cooldown_timer = type(
            "FakeCooldown",
            (),
            {"dismiss": lambda _self: asyncio.sleep(0)},
        )()
        state.reconnect_manager = None

        await state.stop_engine(forget_position=True)

        self.assertTrue(state.simulation_engine is None)
        self.assertTrue(state.clear_last_position.called)

    async def test_restore_cancels_route_planning_before_it_can_push_position(self):
        location = FakeLocationService()
        engine = SimulationEngine(location)
        engine.current_position = Coordinate(lat=25.0, lng=121.0)

        planner_started = asyncio.Event()
        release_planner = asyncio.Event()

        async def blocked_plan(start, end, mode, **_kwargs):
            planner_started.set()
            await release_planner.wait()
            return RoutePlan(coords=[start, end], distance_m=100.0)

        engine.route_planner.plan_leg = blocked_plan
        task = engine.start_background(
            engine.navigate(
                Coordinate(lat=25.01, lng=121.01),
                MovementMode.WALKING,
            )
        )

        await asyncio.wait_for(planner_started.wait(), timeout=1.0)
        await engine.restore()
        release_planner.set()
        await asyncio.gather(task, return_exceptions=True)

        self.assertEqual(location.clear_calls, 1)
        self.assertEqual(location.set_calls, [])
        self.assertIsNone(engine.current_position)
        self.assertFalse(engine.has_active_work())

    async def test_legacy_location_awaits_protocol_and_closes_each_channel(self):
        lockdown = FakeLegacyLockdown()
        service = LegacyLocationService(lockdown)

        await service.set(25.0375, 121.5637)
        await service.clear()

        self.assertEqual(lockdown.service_name, "com.apple.dt.simulatelocation")
        self.assertEqual(len(lockdown.channels), 2)
        self.assertTrue(all(channel.closed for channel in lockdown.channels))
        self.assertEqual(lockdown.channels[0].payloads[0], struct.pack(">I", 0))
        self.assertEqual(lockdown.channels[1].payloads, [struct.pack(">I", 1)])

    async def test_disconnect_closes_location_and_transport_resources(self):
        manager = DeviceManager()
        location = FakeLocationService()
        provider = FakeClosable()
        rsd = FakeClosable()
        tunnel_context = FakeContext()
        tunnel_proxy = FakeClosable()
        usbmux = FakeClosable()
        process = FakeProcess()
        log_task = asyncio.create_task(asyncio.sleep(60))
        conn = _ActiveConnection(
            udid="device-1",
            lockdown=rsd,
            ios_version="17.0",
            location_service=location,
            dvt_provider=provider,
            rsd=rsd,
            tunnel_context=tunnel_context,
            tunnel_proxy=tunnel_proxy,
            usbmux_lockdown=usbmux,
            tunnel_process=process,
            tunnel_log_task=log_task,
        )
        manager._connections[conn.udid] = conn

        await manager.disconnect(conn.udid)

        self.assertEqual(location.clear_calls, 1)
        self.assertEqual(location.close_calls, 1)
        self.assertTrue(provider.closed)
        self.assertTrue(rsd.closed)
        self.assertTrue(tunnel_context.closed)
        self.assertTrue(tunnel_proxy.closed)
        self.assertTrue(usbmux.closed)
        self.assertTrue(process.waited)
        self.assertTrue(process.stdin.closed)
        self.assertTrue(log_task.done())


class ValidationRegressionTests(unittest.TestCase):
    def test_invalid_speed_cannot_create_an_infinite_interpolation(self):
        with self.assertRaises(ValueError):
            make_speed_profile(-1)

        coords = [Coordinate(lat=25.0, lng=121.0), Coordinate(lat=26.0, lng=121.0)]
        with self.assertRaises(ValueError):
            RouteInterpolator.interpolate(coords, speed_mps=-1.0)

        with self.assertRaises(ValueError):
            RouteInterpolator.interpolate(coords, speed_mps=0.1 / 3.6)

    def test_api_schema_rejects_unbounded_movement_inputs(self):
        with self.assertRaises(ValueError):
            NavigateRequest(lat=25.0, lng=121.0, speed_kmh=-1.0)


class TunnelCleanupRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_dvt_reconnect_closes_old_instrument_before_replacing_provider(self):
        import services.location_service as location_service_module

        old_provider = FakeClosable()
        old_instrument = FakeClosable()

        class NewProvider:
            def __init__(self, _lockdown):
                self.entered = False

            async def __aenter__(self):
                self.entered = True
                return self

            async def close(self):
                return None

        async def no_sleep(_delay):
            return None

        service = DvtLocationService(old_provider, lockdown=object())
        service._location_sim = old_instrument
        with patch.object(location_service_module, "DvtProvider", NewProvider), \
                patch.object(location_service_module.asyncio, "sleep", no_sleep):
            await service._reconnect()

        self.assertTrue(old_instrument.closed)
        self.assertTrue(old_provider.closed)
        self.assertIsInstance(service._dvt, NewProvider)

    async def test_tunnel_failure_closes_rsd_process_and_original_lockdown(self):
        import core.device_manager as device_manager_module

        manager = DeviceManager()
        process = FakeProcess()
        original_lockdown = FakeClosable()
        log_task = asyncio.create_task(asyncio.sleep(60))

        async def fake_spawn(_args, _udid):
            return process, {"address": "127.0.0.1", "port": 12345}, log_task

        class FailingRsd:
            def __init__(self, _address):
                self.closed = False

            async def connect(self):
                raise RuntimeError("RSD unavailable")

            async def close(self):
                self.closed = True

        manager._spawn_tunnel_sidecar = fake_spawn
        with patch.object(device_manager_module, "RemoteServiceDiscoveryService", FailingRsd):
            with self.assertRaises(RuntimeError):
                await manager._connect_tunnel(
                    "device-1", original_lockdown, "17.0", "Test Device"
                )

        self.assertTrue(process.waited)
        self.assertTrue(process.stdin.closed)
        self.assertTrue(original_lockdown.closed)
        self.assertTrue(log_task.done())

    async def test_failed_legacy_clear_is_not_reported_as_success(self):
        class FailingLockdown:
            async def start_lockdown_developer_service(self, _name):
                class FailingChannel:
                    async def sendall(self, _payload):
                        raise OSError("device gone")

                    async def close(self):
                        return None

                return FailingChannel()

        service = LegacyLocationService(FailingLockdown())
        with self.assertRaises(DeviceLostError):
            await service.clear()


class RestoreEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_restore_without_device_forgets_position_and_succeeds(self):
        import main
        from api import location as loc_api

        main.app_state.simulation_engine = None
        main.app_state.device_manager._connections.clear()
        main.app_state._last_position = {"lat": 1.0, "lng": 2.0}
        with patch.object(main.app_state, "save_settings"):
            result = await loc_api.restore()
        self.assertEqual(result["status"], "restored")
        self.assertFalse(result["device_connected"])
        self.assertIsNone(main.app_state._last_position)

    async def test_restore_during_unplug_runs_device_lost_cleanup(self):
        import main
        from fastapi import HTTPException
        from api import location as loc_api

        class UnpluggedService(FakeLocationService):
            async def clear(self) -> None:
                raise DeviceLostError("USB unplugged")

        engine = SimulationEngine(UnpluggedService())
        main.app_state.simulation_engine = engine
        main.app_state._last_position = {"lat": 1.0, "lng": 2.0}
        with patch.object(main.app_state, "save_settings"):
            with self.assertRaises(HTTPException) as ctx:
                await loc_api.restore()
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(ctx.exception.detail["code"], "device_lost")
        self.assertIsNone(main.app_state.simulation_engine)
        self.assertIsNone(main.app_state._last_position)

    async def test_restore_success_clears_device_and_saved_position(self):
        import main
        from api import location as loc_api

        svc = FakeLocationService()
        engine = SimulationEngine(svc)
        engine.current_position = Coordinate(lat=25.0, lng=121.0)
        main.app_state.simulation_engine = engine
        main.app_state._last_position = {"lat": 25.0, "lng": 121.0}
        with patch.object(main.app_state, "save_settings"):
            result = await loc_api.restore()
        self.assertEqual(result, {"status": "restored", "device_connected": True})
        self.assertEqual(svc.clear_calls, 1)
        self.assertIsNone(engine.current_position)
        self.assertIsNone(main.app_state._last_position)
        main.app_state.simulation_engine = None


if __name__ == "__main__":
    unittest.main()
