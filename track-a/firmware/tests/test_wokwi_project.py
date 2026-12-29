"""Static checks of the Wokwi project against the firmware it simulates.

Wokwi itself needs a token and a browser, so CI cannot run the simulation. These
tests catch the drift that would only show up there: a pin moved in one file,
an interval changed in another, a scenario waiting for a line the firmware no
longer prints.
"""

from __future__ import annotations

import configparser
import json
import re
import tomllib
from pathlib import Path

import pytest
import yaml

FIRMWARE = Path(__file__).resolve().parents[1]
EDGE_README = FIRMWARE.parent / "edge" / "README.md"
SOURCE = (FIRMWARE / "src" / "main.cpp").read_text(encoding="utf-8")


def define(name: str) -> str:
    match = re.search(rf'^#define {name} "?([^"\n]+?)"?$', SOURCE, re.MULTILINE)
    assert match, f"main.cpp has no default for {name}"
    return match.group(1)


def firmware_pin(constant: str) -> str:
    """Wokwi pin name of a `constexpr uint8_t kXxxPin = A1;` or `= 3;` in main.cpp."""
    match = re.search(rf"constexpr uint8_t {constant} = (A?\d+);", SOURCE)
    assert match, f"main.cpp does not set {constant} to an analog or digital pin"
    return match.group(1)


def build_environments() -> dict[str, int]:
    """PlatformIO environment name -> SAMPLE_INTERVAL_MS it builds with."""
    ini = configparser.ConfigParser(interpolation=None)
    ini.read(FIRMWARE / "platformio.ini", encoding="utf-8")
    environments = {}
    for section in ini.sections():
        if section.startswith("env:"):
            flags = ini[section].get("build_flags", "")
            interval = re.search(r"-DSAMPLE_INTERVAL_MS=(\d+)UL", flags)
            assert interval, f"{section} does not set SAMPLE_INTERVAL_MS"
            environments[section.removeprefix("env:")] = int(interval.group(1))
    return environments


@pytest.fixture(scope="module")
def diagram() -> dict:
    return json.loads((FIRMWARE / "diagram.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def wokwi() -> dict:
    return tomllib.loads((FIRMWARE / "wokwi.toml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def steps() -> list[dict]:
    scenario = yaml.safe_load((FIRMWARE / "scenarios" / "sensor-changes.yaml").read_text(encoding="utf-8"))
    assert scenario["version"] == 1
    for step in scenario["steps"]:
        assert isinstance(step, dict) and len(step) == 1, f"a step is one action: {step!r}"
    return scenario["steps"]


def wait_serial_texts(steps: list[dict]) -> list[str]:
    return [step["wait-serial"] for step in steps if "wait-serial" in step]


def wokwi_environment(wokwi: dict) -> str:
    match = re.fullmatch(r"\.pio/build/([^/]+)/firmware\.hex", wokwi["wokwi"]["firmware"])
    assert match, f"wokwi.toml firmware is not a PlatformIO hex: {wokwi['wokwi']['firmware']}"
    return match.group(1)


def nets(diagram: dict):
    """`find(pin)` -> the net a pin is on, following every wire.

    The breadboard's four power rails are continuous (confirmed in a Wokwi run, where sensors
    far from the UNO's jumper are powered), so all holes of one rail are one node.
    """
    breadboards = {part["id"] for part in diagram["parts"] if part["type"].startswith("wokwi-breadboard")}
    parent: dict[str, str] = {}

    def node(pin: str) -> str:
        part, _, name = pin.partition(":")
        rail = re.fullmatch(r"([tb][pn])\.\d+", name)
        return f"{part}:{rail.group(1)}" if part in breadboards and rail else pin

    def find(pin: str) -> str:
        pin = node(pin)
        while parent.setdefault(pin, pin) != pin:
            parent[pin] = parent[parent[pin]]
            pin = parent[pin]
        return pin

    for start, end, *_ in diagram["connections"]:
        parent[find(start)] = find(end)
    return find


def test_every_wire_ends_on_a_declared_part_or_the_uno(diagram: dict):
    parts = {part["id"] for part in diagram["parts"]}
    assert len(parts) == len(diagram["parts"]), "duplicate part ids"
    for start, end, *_ in diagram["connections"]:
        assert {start.split(":")[0], end.split(":")[0]} <= parts, (start, end)


@pytest.mark.parametrize(
    ("constant", "part", "pin_name"),
    [
        ("kDhtPin", "dht", "SDA"),
        ("kLightPin", "light", "AO"),
        ("kDustPin", "dust", "Vo"),
        ("kDustLedPin", "dust", "LED"),
        ("kCoPin", "mq7", "AOUT"),
        ("kSoundPin", "mic", "OUT"),
    ],
)
def test_the_sensor_signal_wire_lands_on_the_pin_the_firmware_reads(diagram: dict, constant: str, part: str, pin_name: str):
    wires = {frozenset(wire[:2]) for wire in diagram["connections"]}
    assert frozenset({f"uno:{firmware_pin(constant)}", f"{part}:{pin_name}"}) in wires


def test_wokwi_runs_a_firmware_environment_that_exists(wokwi: dict):
    environment = wokwi_environment(wokwi)
    assert environment in build_environments()
    assert wokwi["wokwi"]["elf"] == f".pio/build/{environment}/firmware.elf"


def test_the_source_default_interval_is_the_simulation_interval(wokwi: dict):
    """The README promises that pasting the source into web Wokwi samples as often as `uno-fast`."""
    default = int(define("SAMPLE_INTERVAL_MS").removesuffix("UL"))
    assert default == build_environments()[wokwi_environment(wokwi)]


def test_the_edge_readme_connects_to_the_port_wokwi_opens(wokwi: dict):
    advertised = re.findall(r"rfc2217://localhost:(\d+)", EDGE_README.read_text(encoding="utf-8"))
    assert advertised, "edge README no longer says how to reach Wokwi"
    assert {int(port) for port in advertised} == {wokwi["wokwi"]["rfc2217ServerPort"]}


def test_the_scenario_waits_for_exactly_the_boot_line_the_firmware_prints(wokwi: dict, steps: list[dict]):
    boot = json.loads(wait_serial_texts(steps)[0])
    assert boot == {
        "type": "boot",
        "firmware_version": define("FIRMWARE_VERSION"),
        "sensor_revision": define("SENSOR_REVISION"),
        "interval_ms": build_environments()[wokwi_environment(wokwi)],
    }


def test_the_scenario_expects_the_readings_the_diagram_starts_with(diagram: dict, steps: list[dict]):
    attrs = next(part["attrs"] for part in diagram["parts"] if part["id"] == "dht")
    expected = f'"temp_c":{float(attrs["temperature"]):.1f},"rh_pct":{float(attrs["humidity"]):.1f}'
    first_change = next(i for i, step in enumerate(steps) if "set-control" in step)
    assert expected in wait_serial_texts(steps[:first_change])


def test_the_scenario_only_drives_parts_the_diagram_has(diagram: dict, steps: list[dict]):
    parts = {part["id"] for part in diagram["parts"]}
    controls = [step["set-control"] for step in steps if "set-control" in step]
    assert controls
    for control in controls:
        assert control["part-id"] in parts
        assert {"name", "value"} <= control.keys()


def test_the_scenario_waits_for_each_value_after_it_sets_it(steps: list[dict]):
    """A set-control with no wait-serial after it checks nothing."""
    for before, after in zip(steps, steps[1:]):
        if "set-control" in before and "set-control" not in after:
            assert "wait-serial" in after, f"nothing waits for {before['set-control']}"
    assert "wait-serial" in steps[-1]


UNO_GROUNDS = ("GND.1", "GND.2", "GND.3")
# part -> (power pin, ground pins). The dust chip's V-LED is not here: it is fed through the resistor.
SUPPLY_PINS = {
    "dht": ("VCC", ("GND",)),
    "light": ("VCC", ("GND",)),
    "mq7": ("VCC", ("GND",)),
    "dust": ("Vcc", ("S-GND", "LED-GND")),
    "mic": ("VCC", ("GND",)),
}


# The chip's Vo goes through the UNO's 5 V ADC reference; 2.5 V was measured at 512 in Wokwi.
def dust_raw_for(volts: float) -> int:
    return min(1023, round(volts / 5 * 1024))


# Wokwi's MQ2 model at its default 400 ppm, measured in Wokwi. An MQ-7 would read differently.
MQ2_ADC_AT_400_PPM = 907


# The firmware window RMS of the mic chip's square wave: peak volts through the 5 V ADC reference.
def sound_raw_for(volts: float) -> int:
    return round(volts / 5 * 1023)


def grounds(find) -> set[str]:
    return {find(f"uno:{ground}") for ground in UNO_GROUNDS}


@pytest.fixture(scope="module")
def chip() -> dict:
    return json.loads((FIRMWARE / "chips" / "gp2y1010.chip.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def mic_chip() -> dict:
    return json.loads((FIRMWARE / "chips" / "max4466.chip.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("part", SUPPLY_PINS)
def test_every_sensor_is_powered_from_5v_and_ground(diagram: dict, part: str):
    find = nets(diagram)
    power, ground_pins = SUPPLY_PINS[part]
    assert find(f"{part}:{power}") == find("uno:5V")
    for pin in ground_pins:
        assert find(f"{part}:{pin}") in grounds(find), pin


def test_5v_is_not_shorted_to_ground(diagram: dict):
    find = nets(diagram)
    assert find("uno:5V") not in grounds(find)


def test_the_dust_led_is_fed_from_5v_through_150_ohms(diagram: dict):
    """The datasheet circuit: V-LED sits behind the resistor, never on 5V directly."""
    resistor = next(part for part in diagram["parts"] if part["id"] == "rled")
    assert resistor["type"] == "wokwi-resistor" and resistor["attrs"]["value"] == "150"
    find = nets(diagram)
    assert find("rled:1") == find("uno:5V")
    assert find("dust:V-LED") == find("rled:2")
    assert find("rled:2") not in {find("uno:5V"), *grounds(find)}


def test_the_dust_led_capacitor_is_across_v_led_and_led_gnd_with_plus_on_v_led(diagram: dict):
    """Datasheet Fig. 1: 220 uF from V-LED (behind the 150 ohm resistor) to LED-GND, + on V-LED."""
    pins = json.loads((FIRMWARE / "chips" / "cap-220uf.chip.json").read_text(encoding="utf-8"))["pins"]
    assert [pin for pin in pins if pin] == ["+", "-"]
    capacitor = next(part for part in diagram["parts"] if part["id"] == "cled")
    assert capacitor["type"] == "chip-cap-220uf"
    find = nets(diagram)
    assert find("cled:+") == find("dust:V-LED") == find("rled:2")
    assert find("cled:-") == find("dust:LED-GND")
    assert find("cled:-") in grounds(find)


def test_wokwi_loads_the_chips_the_diagram_uses(diagram: dict, wokwi: dict):
    entries = {entry["name"]: entry for entry in wokwi["chip"]}
    assert set(entries) == {"gp2y1010", "max4466", "cap-220uf"}
    for name, entry in entries.items():
        assert entry["binary"] == f"chips/{name}.chip.wasm"
        assert (FIRMWARE / "chips" / f"{name}.chip.json").is_file()
        assert (FIRMWARE / "chips" / f"{name}.chip.c").is_file()
    assert {part["type"] for part in diagram["parts"] if part["type"].startswith("chip-")} == {f"chip-{name}" for name in entries}


def test_the_dust_sensor_has_the_six_datasheet_pins_in_order_and_all_are_wired(diagram: dict, chip: dict):
    pins = [pin for pin in chip["pins"] if pin]
    assert pins == ["V-LED", "LED-GND", "LED", "S-GND", "Vo", "Vcc"]
    wired = {pin.partition(":")[2] for wire in diagram["connections"] for pin in wire[:2] if pin.startswith("dust:")}
    assert wired == set(pins)


def test_the_scenario_only_moves_controls_the_chip_declares(diagram: dict, steps: list[dict], chip: dict):
    declared = {control["id"] for control in chip["controls"]}
    assert set(next(part["attrs"] for part in diagram["parts"] if part["id"] == "dust")) <= declared
    driven = {step["set-control"]["name"] for step in steps if step.get("set-control", {}).get("part-id") == "dust"}
    assert driven and driven <= declared


def test_the_scenario_expects_the_dust_reading_the_chip_makes_at_each_voltage(diagram: dict, steps: list[dict]):
    start = float(next(part["attrs"]["outputVolts"] for part in diagram["parts"] if part["id"] == "dust"))
    first_change = next(i for i, step in enumerate(steps) if "set-control" in step)
    assert any(f'"dust_raw":{dust_raw_for(start)},' in text for text in wait_serial_texts(steps[:first_change]))
    changes = 0
    for before, after in zip(steps, steps[1:]):
        control = before.get("set-control", {})
        if control.get("part-id") == "dust":
            assert f'"dust_raw":{dust_raw_for(float(control["value"]))},' in after.get("wait-serial", ""), control
            changes += 1
    assert changes >= 2


def test_the_scenario_expects_the_co_reading_the_gas_sensor_model_makes(diagram: dict, steps: list[dict]):
    gas = next(part for part in diagram["parts"] if part["id"] == "mq7")
    assert gas["type"] == "wokwi-gas-sensor" and gas["attrs"].get("ppm", "400") == "400"
    samples = [text for text in wait_serial_texts(steps) if '"dust_raw"' in text]
    assert samples and all(text.endswith(f'"co_raw":{MQ2_ADC_AT_400_PPM},"sound_raw":0}}') for text in samples)


def test_the_microphone_chip_has_only_vcc_gnd_and_out_and_all_are_wired(diagram: dict, mic_chip: dict):
    pins = [pin for pin in mic_chip["pins"] if pin]
    assert pins == ["VCC", "GND", "OUT"]
    wired = {pin.partition(":")[2] for wire in diagram["connections"] for pin in wire[:2] if pin.startswith("mic:")}
    assert wired == set(pins)


def test_the_scenario_expects_the_sound_reading_the_chip_makes_at_each_amplitude(diagram: dict, steps: list[dict], mic_chip: dict):
    """Silent by default (exactly 0), then a 1 V peak square wave read back as a prefix, then silent again."""
    mic = next(part for part in diagram["parts"] if part["id"] == "mic")
    assert mic["type"] == "chip-max4466" and float(mic["attrs"].get("amplitudeVolts", "0")) == 0
    [control] = [c for c in mic_chip["controls"] if c["id"] == "amplitudeVolts"]
    changes = [(i, step["set-control"]) for i, step in enumerate(steps) if step.get("set-control", {}).get("part-id") == "mic"]
    assert [c["name"] for _, c in changes] == ["amplitudeVolts"] * 2
    (loud_at, loud), (quiet_at, quiet) = changes
    assert control["min"] <= float(loud["value"]) <= control["max"]
    heard = steps[loud_at + 1]["wait-serial"]
    assert heard.startswith('"sound_raw":') and not heard.endswith("}")
    assert str(sound_raw_for(float(loud["value"]))).startswith(heard.removeprefix('"sound_raw":'))
    assert float(quiet["value"]) == 0
    assert steps[quiet_at + 1]["wait-serial"] == '"sound_raw":0}'


def test_the_documented_scenario_timeout_covers_every_wait(wokwi: dict, steps: list[dict]):
    readme = (FIRMWARE / "README.md").read_text(encoding="utf-8")
    timeouts = [int(value) for value in re.findall(r"--timeout (\d+)", readme)]
    assert timeouts
    interval = build_environments()[wokwi_environment(wokwi)]
    assert min(timeouts) >= len(wait_serial_texts(steps)) * interval
