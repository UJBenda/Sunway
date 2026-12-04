"""End-to-end check of plugin_sunway: real HA + solax_modbus core + simulated Sunway inverter on Modbus TCP.

How to run (in a checkout of wills106/homeassistant-solax-modbus):
    uv sync --locked --all-groups
    cp plugin_sunway.py custom_components/solax_modbus/plugin_sunway.py
    cp test_plugin_sunway_e2e.py tests/unit/
    uv run pytest tests/unit/test_plugin_sunway_e2e.py
The entity/state report is written to e2e_report.txt in pytest's tmp_path (printed path on failure).
"""

import asyncio
import struct
from typing import Any

import pytest
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT, CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_component import async_update_entity
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.solax_modbus.const import CONF_MODBUS_ADDR, CONF_PLUGIN, DOMAIN

UNIT = 247


def _s32(v: int) -> list[int]:
    v &= 0xFFFFFFFF
    return [v >> 16, v & 0xFFFF]


def _str(s: str, words: int) -> list[int]:
    b = s.encode().ljust(words * 2, b"\0")
    return [int.from_bytes(b[i : i + 2], "big") for i in range(0, words * 2, 2)]


class SunwaySim:
    """Minimal Modbus TCP server (FC 3/6/16) that mimics the STT-10KTL, including its SN quirk."""

    def __init__(self) -> None:
        r: dict[int, int] = {}

        def put(addr: int, words: list[int]) -> None:
            for i, w in enumerate(words):
                r[addr + i] = w & 0xFFFF

        put(10000, _str("STT10KTL12345678", 8))
        put(10008, [0x3004])  # WTS-10KW-3P
        put(10011, [0x0105])
        put(10100, [(26 << 8) | 12, (4 << 8) | 10, (30 << 8) | 15])
        put(10104, [21])
        put(10105, [2])
        put(10994, _s32(-1200) + _s32(300) + _s32(450) + _s32(-450))  # meter L1..L3, total
        put(11006, [4005, 4010, 3998, 2310, 52, 2315, 48, 2308, 50, 5001])
        put(11016, _s32(3200))
        put(11020, _s32(123456) + _s32(4321))
        put(11028, _s32(4100))
        put(11032, [355, 412, 298, 301])
        put(11038, [3605, 61, 3550, 58])
        put(11062, _s32(2200) + _s32(1900))
        put(40200, [2305, 21, 5000, 0])
        put(40204, _s32(480))
        put(40210, [2311, 18, 5000, 0])
        put(40214, _s32(410))
        put(40220, [2299, 15, 5000, 0])
        put(40224, _s32(350))
        put(40230, _s32(1240))
        put(40236, _s32(1050))
        put(40242, _s32(1080))
        put(40248, _s32(1070))
        put(40254, [5120, (-123) & 0xFFFF, 0, 0])
        put(40258, _s32(-630))
        put(41000, [52, 31, 0, 84, 61, 157, 190])  # daily: export, import, -, charge, discharge, pv, load
        put(41102, _s32(15000) + _s32(22000) + _s32(800) + _s32(31000) + _s32(29500))
        put(42000, [1, 2, 3, 0x0102, 0x0201, 500, 600])
        put(43000, [7550, 9800, 2, (-55) & 0xFFFF])  # SOC, SOH, status, pack temp -5.5 C
        put(43009, [(-30) & 0xFFFF, 0, (-75) & 0xFFFF, 0, 3312, 0, 3298])
        put(43016, _s32(0) + _s32(4))
        put(25100, [1, 0, 0, 500])
        put(50000, [2, 1, 0, 0, 2300, 5000, 0, 1, 0, 150])
        put(50202, [1, 300, 0, 0, 0, 0, 0, 0, 1, 0])  # 50202..50211
        put(52502, [1, 200, 1, 100])
        put(53006, [0b000101])
        # period 1: charge, PV+grid, -, 80.0 %, -, 02:00-05:30
        put(53007, [1, 1, 0xFFFF, 800, 0xFFFF, 2 * 256, 5 * 256 + 30])
        self.regs = r
        self.writes: list[tuple[int, list[int]]] = []
        self.server: asyncio.Server | None = None
        self.port = 0

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        assert self.server
        self.server.close()
        await self.server.wait_closed()

    def _pdu(self, pdu: bytes) -> bytes:
        fc = pdu[0]
        if fc == 3:
            addr, cnt = struct.unpack(">HH", pdu[1:5])
            if addr == 10000 and cnt == 4:  # the real inverter's quirk: always 16 data bytes for the SN
                data = b"".join(struct.pack(">H", self.regs.get(addr + i, 0)) for i in range(8))
                return bytes([3, 8]) + data
            data = b"".join(struct.pack(">H", self.regs.get(addr + i, 0)) for i in range(cnt))
            return bytes([3, len(data)]) + data
        if fc == 6:
            addr, val = struct.unpack(">HH", pdu[1:5])
            self.regs[addr] = val
            self.writes.append((addr, [val]))
            return pdu[:5]
        if fc == 16:
            addr, cnt, _bc = struct.unpack(">HHB", pdu[1:6])
            vals = list(struct.unpack(f">{cnt}H", pdu[6 : 6 + 2 * cnt]))
            for i, v in enumerate(vals):
                self.regs[addr + i] = v
            self.writes.append((addr, vals))
            return pdu[:5]
        return bytes([fc | 0x80, 1])

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                hdr = await reader.readexactly(7)
                tid, pid, length, unit = struct.unpack(">HHHB", hdr)
                pdu = await reader.readexactly(length - 1)
                if unit != UNIT:
                    continue
                resp = self._pdu(pdu)
                writer.write(struct.pack(">HHHB", tid, pid, len(resp) + 1, unit) + resp)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionResetError):
            pass
        finally:
            writer.close()


@pytest.fixture
async def sim(socket_enabled: None) -> Any:
    s = SunwaySim()
    await s.start()
    yield s
    await s.stop()


async def _wait(hass: HomeAssistant, cond: Any, timeout: float = 30) -> None:
    for _ in range(int(timeout * 10)):
        await hass.async_block_till_done()
        if cond():
            return
        await asyncio.sleep(0.1)
    raise AssertionError("condition not met in time")


@pytest.mark.enable_socket
async def test_sunway_end_to_end(hass: HomeAssistant, enable_custom_integrations: None, sim: SunwaySim, caplog: Any, tmp_path: Any) -> None:
    opts = {
        CONF_NAME: "FVE",
        "interface": "tcp",
        CONF_HOST: "127.0.0.1",
        CONF_PORT: sim.port,
        CONF_MODBUS_ADDR: UNIT,
        CONF_PLUGIN: "sunway",
        CONF_SCAN_INTERVAL: 5,
        "scan_interval_medium": 5,
        "scan_interval_fast": 5,
    }
    hass.config.components.add("usb")  # USB discovery is irrelevant for Modbus TCP and its deps are not installed here
    entry = MockConfigEntry(domain=DOMAIN, title="FVE", data={}, options=opts)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    reg = er.async_get(hass)

    def eid(key: str, platform: str = "sensor") -> str | None:
        return reg.async_get_entity_id(platform, DOMAIN, f"FVE_{key}")

    await _wait(
        hass,
        lambda: (e := eid("battery_soc")) is not None
        and hass.states.get(e) is not None
        and hass.states.get(e).state not in ("unknown", "unavailable"),
    )
    await _wait(
        hass, lambda: (e := eid("hybrid_inverter_working_mode", "select")) is not None and hass.states.get(e).state not in ("unknown", "unavailable")
    )

    def st(key: str, platform: str = "sensor") -> str:
        e = eid(key, platform)
        assert e, f"no entity for {platform}.{key}"
        s = hass.states.get(e)
        return s.state if s else "<no state>"

    for ent in er.async_entries_for_config_entry(reg, entry.entry_id):
        if ent.domain == "switch" and not ent.disabled_by:
            await async_update_entity(hass, ent.entity_id)  # what HA's 30 s entity polling does
    await hass.async_block_till_done()
    out = open(tmp_path / "e2e_report.txt", "w", encoding="utf-8")
    print = lambda *a, **k: (out.write(" ".join(str(x) for x in a) + "\n"), out.flush())  # noqa: A001
    report = {}
    for ent in sorted(er.async_entries_for_config_entry(reg, entry.entry_id), key=lambda x: x.entity_id):
        s = hass.states.get(ent.entity_id)
        report[ent.entity_id] = (ent.unique_id, s.state if s else ("<disabled>" if ent.disabled_by else "<no state>"))
    print("\n=== ENTITIES ===")
    for k, (uid, v) in report.items():
        print(f"{k:70} {v}")
    print("=== LOG ===")
    for rec in caplog.records:
        if rec.levelname in ("WARNING", "ERROR") and "solax_modbus" in rec.name:
            print(rec.levelname, rec.name, rec.getMessage()[:300])

    try:
        assert st("battery_soc") == "76"
        assert st("inverter_sn") == "STT10KTL12345678"
        assert st("total_power_on_meter") == "-450"
        assert st("bms_pack_temperature") == "-5.5"
        assert st("total_pv_generation_today") == "15.7"
        assert st("hybrid_inverter_working_mode", "select") == "Ekonomický režim"
        assert st("priority_power_output_setting", "select") == "Priorita výstupu z baterie"
        assert st("eps_ups_function_switch", "switch") == "on"
        assert st("on_grid_battery_dod", "number") == "20.0"
        assert st("ems_total_ac_power_setting", "number") == "3000"

        # --- writes ---
        sim.writes.clear()
        await hass.services.async_call(
            "select", "select_option", {"entity_id": eid("hybrid_inverter_working_mode", "select"), "option": "Obecný režim"}, blocking=True
        )
        await hass.services.async_call("number", "set_value", {"entity_id": eid("on_grid_battery_dod", "number"), "value": 15}, blocking=True)
        await hass.services.async_call(
            "number", "set_value", {"entity_id": eid("ems_battery_power_setting", "number"), "value": -2500}, blocking=True
        )
        await hass.services.async_call("switch", "turn_off", {"entity_id": eid("eps_ups_function_switch", "switch")}, blocking=True)
        # periods: values come from the inverter, not from local defaults
        assert st("period_1_charge_discharge_mode", "select") == "Nabíjení"
        assert st("period_1_start_time", "select") == "02:00"
        assert st("period_1_stop_time", "select") == "05:30"
        assert st("period_1_power_limit", "number") == "80.0"
        assert st("period_1_ac_charge_enable", "switch") == "on"
        assert [st(f"period_{n}_charge_discharge_enable", "switch") for n in (1, 2, 3)] == ["on", "off", "on"]
        # period 2: every change is written straight away
        await hass.services.async_call(
            "select", "select_option", {"entity_id": eid("period_2_charge_discharge_mode", "select"), "option": "Vybíjení"}, blocking=True
        )
        await hass.services.async_call(
            "select", "select_option", {"entity_id": eid("period_2_start_time", "select"), "option": "17:00"}, blocking=True
        )
        await hass.services.async_call(
            "select", "select_option", {"entity_id": eid("period_2_stop_time", "select"), "option": "21:37"}, blocking=True
        )
        await hass.services.async_call("number", "set_value", {"entity_id": eid("period_2_power_limit", "number"), "value": 60}, blocking=True)
        await hass.services.async_call("switch", "turn_on", {"entity_id": eid("period_2_ac_charge_enable", "switch")}, blocking=True)
        await hass.services.async_call("switch", "turn_on", {"entity_id": eid("period_2_charge_discharge_enable", "switch")}, blocking=True)
        await hass.services.async_call("switch", "turn_off", {"entity_id": eid("period_3_charge_discharge_enable", "switch")}, blocking=True)
        # re-send buttons use the inverter's values (period 1 untouched in HA)
        await hass.services.async_call("button", "press", {"entity_id": eid("save_period_1", "button")}, blocking=True)
        await hass.services.async_call("button", "press", {"entity_id": eid("save_periods_enable_state", "button")}, blocking=True)
        print("=== WRITES ===")
        for wr in sim.writes:
            print(wr)
        w = sim.writes
        assert (50000, [1]) in w and (52503, [150]) in w and (50207, [(-250) & 0xFFFF]) in w and (50001, [0]) in w
        assert (53014, [2]) in w and (53019, [17 * 256]) in w and (53020, [21 * 256 + 37]) in w and (53017, [600]) in w and (53015, [1]) in w
        masks = [v for a, v in w if a == 53006]
        assert masks == [[0b000111], [0b000011], [0b000011]], masks  # +P2, -P3, re-send; P1 stays on
        assert (53007, [1, 1, 0xFFFF, 800, 0xFFFF, 2 * 256, 5 * 256 + 30]) in w
        # state follows the inverter after the next poll
        await asyncio.sleep(6)
        for ent in er.async_entries_for_config_entry(reg, entry.entry_id):
            if ent.domain == "switch" and not ent.disabled_by:
                await async_update_entity(hass, ent.entity_id)
        await hass.async_block_till_done()
        assert [st(f"period_{n}_charge_discharge_enable", "switch") for n in (1, 2, 3)] == ["on", "on", "off"]
        assert st("period_2_stop_time", "select") == "21:37" and st("period_2_power_limit", "number") == "60.0"

    except BaseException as ex:
        import traceback

        print(f"report: {tmp_path}/e2e_report.txt")
        print("FAILED:", "".join(traceback.format_exception(ex))[-1500:])
        raise
    finally:
        print("=== WRITES ===")
        for wr in sim.writes:
            print(wr)
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
