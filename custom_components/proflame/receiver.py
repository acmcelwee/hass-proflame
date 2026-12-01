"""Where the frames a radio hears come from.

Frame sources provide signed microsecond durations to the handset decoder.
BroadSniff uses the Home Assistant RF receiver platform for temporary capture.
Legacy receiver integrations use their own receive channels:

- ``hackrf_proxy``: the dispatcher signal :data:`SIGNAL_RX_FRAME`, formatted
  with the config entry id, on which hass-hackrf-proxy re-broadcasts the
  daemon's ``rx_frame`` payload verbatim: ``{"timings": [...]}``.
- ``esphome``: the native API's ``InfraredRFReceiveEvent``, which a device
  emits for every burst its ``radio_frequency`` receiver hears and
  aioesphomeapi exposes as a subscription; reached through the esphome
  integration's ``runtime_data``. The same event carries infrared
  receptions, which are set aside.

Timings are signed microseconds, positive for a mark and negative for a space,
and handset following and remote learning see nothing but that list.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, ClassVar

from homeassistant.components import radio_frequency
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .protocol import CE_FREQUENCY, FCC_FREQUENCY

if TYPE_CHECKING:
    from aioesphomeapi import InfraredRFReceiveEvent
    from homeassistant.components.esphome.entry_data import RuntimeEntryData

_LOGGER = logging.getLogger(__name__)

type FrameHandler = Callable[[list[int]], None]

#: Dispatcher signal the hackrf_proxy integration re-broadcasts frames on,
#: formatted with its config entry id. A cross-repository contract kept as a
#: literal on purpose: hass-hackrf-proxy declares the same string, and
#: importing it would couple this integration to one particular transmitter.
#: The learn-flow test pins the format.
SIGNAL_RX_FRAME = "hackrf_proxy_rx_frame_{}"


class FrameSource(ABC):
    """The receive side of one radio, as seen through its own integration."""

    #: The config entry domain whose radios this implementation listens through.
    domain: ClassVar[str]
    setup_only: ClassVar[bool] = False

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Bind to the config entry that owns the radio."""
        self.hass = hass
        self.entry = entry

    @property
    def id(self) -> str:
        """The persisted name of this source, ``"<domain>:<config entry id>"``."""
        return f"{self.domain}:{self.entry.entry_id}"

    @property
    def name(self) -> str:
        """What to call this source in a picker."""
        return self.entry.title

    @abstractmethod
    async def async_available(self) -> bool:
        """Whether the radio can hear anything right now.

        Decides what the picker lists and preselects, so a source whose radio
        cannot be asked (not loaded, offline) answers no rather than guessing.
        """

    @abstractmethod
    @callback
    def async_subscribe(self, handler: FrameHandler) -> CALLBACK_TYPE:
        """Hand every frame the radio hears to ``handler``; returns the unsubscribe."""


class HackrfProxySource(FrameSource):
    """Frames from hass-hackrf-proxy, re-broadcast on a dispatcher signal."""

    domain = "hackrf_proxy"

    async def async_available(self) -> bool:
        """Always: the daemon receives whenever it is not transmitting."""
        return True

    @callback
    def async_subscribe(self, handler: FrameHandler) -> CALLBACK_TYPE:
        """Connect to the signal keyed by the proxy's config entry."""

        @callback
        def on_frame(frame: dict[str, Any]) -> None:
            handler(list(frame.get("timings", [])))

        return async_dispatcher_connect(
            self.hass, SIGNAL_RX_FRAME.format(self.entry.entry_id), on_frame
        )


class EsphomeSource(FrameSource):
    """Frames from an ESPHome device, off the native API's receive event.

    Nothing orders this integration after esphome, so the device's entry may
    not be loaded when the subscription is asked for, and it is unloaded and
    set up again whenever the user reloads it. The subscription therefore
    follows the entry's state: attached to the entry's runtime data when it
    is loaded, let go when it stops being loaded. Within a loaded entry, a
    native API subscription lives on one connection and dies with it, so it
    is made again on every reconnect.
    """

    domain = "esphome"

    async def async_available(self) -> bool:
        """Ask the device whether it has a ``radio_frequency`` receiver.

        Home Assistant's record of the device (``runtime_data.info``) files
        only RF transmitters, so the device itself is asked for its entity
        list — the same round trip the esphome integration makes on every
        connect. It is paid only here, on the user-paced picker path.
        """
        # Deferred so the integration imports on installs without ESPHome.
        from aioesphomeapi import RadioFrequencyCapability, RadioFrequencyInfo  # noqa: PLC0415

        if self.entry.state is not ConfigEntryState.LOADED:
            return False
        entry_data: RuntimeEntryData = self.entry.runtime_data
        if not entry_data.available:
            return False
        infos, _ = await entry_data.client.list_entities_services()
        return any(
            isinstance(info, RadioFrequencyInfo)
            and info.capabilities & RadioFrequencyCapability.RECEIVER
            for info in infos
        )

    @callback
    def async_subscribe(self, handler: FrameHandler) -> CALLBACK_TYPE:
        """Subscribe to receive events for as long as the device entry lives."""
        # Deferred so the integration imports on installs without ESPHome.
        from aioesphomeapi import InfraredInfo  # noqa: PLC0415

        entry = self.entry
        unsub_update: CALLBACK_TYPE | None = None
        unsub_receive: CALLBACK_TYPE | None = None

        @callback
        def on_event(event: InfraredRFReceiveEvent) -> None:
            # One event carries both infrared and RF receptions. Home
            # Assistant keeps no record of RF receivers (its esphome platform
            # files only the transmitters), so RF is recognised as "not one
            # of the infrared entities", which it does keep. Whatever else
            # slips through is not a Proflame frame and fails to decode.
            entry_data: RuntimeEntryData = entry.runtime_data
            if (event.device_id, event.key) in entry_data.info.get(InfraredInfo, {}):
                return
            _LOGGER.debug("%s heard %d timings", entry.title, len(event.timings))
            handler(list(event.timings))

        @callback
        def on_device_update() -> None:
            nonlocal unsub_receive
            entry_data: RuntimeEntryData = entry.runtime_data
            if not entry_data.available:
                unsub_receive = None
            elif unsub_receive is None:
                unsub_receive = entry_data.client.subscribe_infrared_rf_receive(on_event)

        @callback
        def attach() -> None:
            nonlocal unsub_update
            if unsub_update is not None:
                return
            entry_data: RuntimeEntryData = entry.runtime_data
            unsub_update = entry_data.async_subscribe_device_updated(on_device_update)
            on_device_update()

        @callback
        def detach() -> None:
            nonlocal unsub_update, unsub_receive
            if unsub_update is not None:
                unsub_update()
                unsub_update = None
            if unsub_receive is not None:
                unsub_receive()
                unsub_receive = None

        @callback
        def on_state_change() -> None:
            if entry.state is ConfigEntryState.LOADED:
                attach()
            else:
                detach()

        if entry.state is ConfigEntryState.LOADED:
            attach()
        else:
            _LOGGER.debug("%s is not loaded; listening once it is", entry.title)
        unsub_state = entry.async_on_state_change(on_state_change)

        @callback
        def unsubscribe() -> None:
            unsub_state()
            detach()

        return unsubscribe


class BroadSniffSource(FrameSource):
    """Receive a short capture from BroadSniff during handset learning."""

    domain = "broadsniff"
    setup_only = True

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        receiver: er.RegistryEntry,
        frequency: int,
    ) -> None:
        super().__init__(hass, entry)
        self.receiver = receiver
        self.frequency = frequency

    @property
    def id(self) -> str:
        return f"{self.domain}:{self.receiver.id}"

    @property
    def name(self) -> str:
        state = self.hass.states.get(self.receiver.entity_id)
        name = state.name if state is not None else self.receiver.entity_id
        return f"{name} (BroadSniff, setup only)"

    async def async_available(self) -> bool:
        state = self.hass.states.get(self.receiver.entity_id)
        return state is not None and state.state != STATE_UNAVAILABLE

    @callback
    def async_subscribe(self, handler: FrameHandler) -> CALLBACK_TYPE:
        @callback
        def on_signal(signal: radio_frequency.RadioFrequencyReceivedSignal) -> None:
            if signal.frequency is not None and abs(signal.frequency - self.frequency) > 100_000:
                return

            # A Proflame burst contains repeats separated by roughly 4–5 ms.
            # The final long duration can be an artifact of the capture buffer.
            timings = signal.timings
            if timings and abs(timings[-1]) >= 3000:
                timings = timings[:-1]
            start = 0
            for index, duration in enumerate(timings):
                if duration <= -3000:
                    if start < index:
                        handler(timings[start:index])
                    start = index + 1
            if start < len(timings):
                handler(timings[start:])

        return radio_frequency.async_subscribe_receiver(self.hass, self.receiver.id, on_signal)


async def async_list_setup_sources(
    hass: HomeAssistant, frequency: int | None = None
) -> list[FrameSource]:
    """List continuous receivers and BroadSniff receivers for this band."""
    sources = await async_list_sources(hass)
    if not hasattr(radio_frequency, "async_get_receivers"):
        return sources

    receivers: dict[str, int] = {}
    bands = (frequency,) if frequency is not None else (FCC_FREQUENCY, CE_FREQUENCY)
    for band in bands:
        try:
            for entity_id in radio_frequency.async_get_receivers(
                hass, band, radio_frequency.ModulationType.OOK
            ):
                receivers[entity_id] = band
        except HomeAssistantError:
            continue

    registry = er.async_get(hass)
    for entity_id, band in receivers.items():
        receiver = registry.async_get(entity_id)
        if receiver is None:
            continue
        source = async_get_source(hass, f"broadsniff:{receiver.id}", frequency=band)
        if source is not None and await source.async_available():
            sources.append(source)
    return sources


_IMPLEMENTATIONS: dict[str, type[FrameSource]] = {
    HackrfProxySource.domain: HackrfProxySource,
    EsphomeSource.domain: EsphomeSource,
}


async def async_list_sources(hass: HomeAssistant) -> list[FrameSource]:
    """Every source whose radio can hear right now, for the picker."""
    candidates = [
        _IMPLEMENTATIONS[entry.domain](hass, entry)
        for entry in hass.config_entries.async_entries()
        if entry.domain in _IMPLEMENTATIONS
    ]
    return [source for source in candidates if await source.async_available()]


@callback
def async_get_source(
    hass: HomeAssistant, source_id: str, *, frequency: int | None = None
) -> FrameSource | None:
    """Resolve a source, allowing setup-only receivers when a band is given."""
    domain, _, source_key = source_id.partition(":")
    if domain == BroadSniffSource.domain and frequency is not None:
        registry = er.async_get(hass)
        receiver_id = er.async_resolve_entity_id(registry, source_key)
        if receiver_id is None:
            return None
        receiver = registry.async_get(receiver_id)
        if receiver is None or receiver.platform != domain or receiver.config_entry_id is None:
            return None
        entry = hass.config_entries.async_get_entry(receiver.config_entry_id)
        if entry is None or entry.domain != domain:
            return None
        return BroadSniffSource(hass, entry, receiver, frequency)

    entry = hass.config_entries.async_get_entry(source_key)
    implementation = _IMPLEMENTATIONS.get(domain)
    if entry is None or entry.domain != domain or implementation is None:
        return None
    return implementation(hass, entry)


@callback
def async_source_for_entry(hass: HomeAssistant, entry_id: str) -> FrameSource | None:
    """The source a config entry offers, if its integration receives at all.

    The radio that transmits usually hears too, so the transmitter's own entry
    is the receiver to try first.
    """
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain not in _IMPLEMENTATIONS:
        return None
    return _IMPLEMENTATIONS[entry.domain](hass, entry)
