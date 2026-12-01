"""Send Proflame commands in the RM4 Pro's carrier-aware RF format."""

from __future__ import annotations

from base64 import b64encode
from struct import pack

from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .protocol import ProflameCommand

_TICK_US = 8192 / 269
_FRAMES_PER_PACKET = 4
_TRAILING_SILENCE_US = 45_680


@callback
def async_get_rm4_pro_remote(hass: HomeAssistant, transmitter: str) -> str | None:
    """Find the Broadlink remote entity that shares the selected RF transmitter."""
    registry = er.async_get(hass)
    entry = registry.async_get(transmitter)
    if entry is None or entry.platform != "broadlink" or entry.device_id is None:
        return None

    device = dr.async_get(hass).async_get(entry.device_id)
    if device is None or (device.model or "").casefold() != "rm4 pro":
        return None

    return next(
        (
            entity.entity_id
            for entity in er.async_entries_for_device(registry, entry.device_id)
            if entity.domain == "remote"
            and entity.platform == entry.platform
            and entity.config_entry_id == entry.config_entry_id
        ),
        None,
    )


def encode_rm4_pro_packet(command: ProflameCommand) -> bytes:
    """Encode repeated timings and the carrier in one native RM4 Pro packet."""
    frame = command.get_raw_timings()
    # The last duration in a Proflame command is the inter-frame gap.
    # Give the last frame the same longer silence as a learned RM4 packet.
    timings = frame * (_FRAMES_PER_PACKET - 1) + frame[:-1] + [-_TRAILING_SILENCE_US]
    data = bytearray()
    for duration in timings:
        ticks = round(abs(duration) / _TICK_US)
        if ticks < 256:
            data.append(ticks)
        else:
            data.extend(pack(">BH", 0, ticks))

    # In this format the carrier is in kHz and counts towards the payload
    # length. The 0xC0 flag is fixed, and repetitions are part of the timings.
    return pack("<BBHI", 0xB1, 0xC0, len(data) + 4, command.frequency // 1000) + data


async def async_send_rm4_pro(
    hass: HomeAssistant, remote_entity_id: str, command: ProflameCommand
) -> None:
    """Send the packet through the same Broadlink action used for learned codes."""
    state = hass.states.get(remote_entity_id)
    if state is None or state.state != STATE_ON:
        raise HomeAssistantError(f"Broadlink remote {remote_entity_id} must be on and available")

    code = b64encode(encode_rm4_pro_packet(command)).decode("ascii")
    await hass.services.async_call(
        "remote",
        "send_command",
        {"command": f"b64:{code}"},
        target={"entity_id": remote_entity_id},
        blocking=True,
    )
