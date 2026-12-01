"""What a command puts on the air, beyond the frame itself."""

from custom_components.proflame.broadlink import encode_rm4_pro_packet
from custom_components.proflame.protocol import ProflameCommand, Remote, State


def test_command_carries_the_inter_frame_gap() -> None:
    # Transmitters that repeat raw timings back-to-back (ESPHome's
    # remote_transmitter) need the gap inside the timings, or every frame's
    # trailing mark fuses with the next frame's sync.
    command = ProflameCommand(
        Remote(serial1=0x21, serial2=0xDD, version=0x02, key1=0x3A, key2=0x9C),
        State(power=True, flame=3),
        frequency=315_000_000,
    )
    timings = command.get_raw_timings()
    assert timings[-1] == -4150
    assert timings[-2] > 0


def test_rm4_packet_carries_explicit_frequency_and_repeated_frames() -> None:
    command = ProflameCommand(
        Remote(serial1=0x21, serial2=0xDD, version=0x02, key1=0x3A, key2=0x9C),
        State(power=False, flame=2),
        frequency=315_000_000,
    )
    packet = encode_rm4_pro_packet(command)
    assert packet[:2] == bytes([0xB1, 0xC0])
    assert int.from_bytes(packet[2:4], "little") == len(packet) - 4
    assert int.from_bytes(packet[4:8], "little") == 315_000
    durations = [round(abs(value) * 269 / 8192) for value in command.get_raw_timings()]
    assert packet[8:-3] == bytes(durations * 3 + durations[:-1])
    assert packet[-3:] == bytes([0, 5, 220])
