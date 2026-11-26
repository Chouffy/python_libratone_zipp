"""Libratone (Libre Wireless LUCI-style) UDP protocol: frames, commands, value maps.

Pure Python, no Home Assistant imports, so it can be tested and reused standalone.

Frame layout (big endian), from the decompiled Android app (com.libratone.luci.LUCIPacket)
and confirmed with packet captures:

    aaaa  tt  cccc  ss  rrrr  llll  data...
    |     |   |     |   |     |
    |     |   |     |   |     +-- data length
    |     |   |     |   +-------- random request id (echoed in replies)
    |     |   |     +------------ status
    |     |   +------------------ command id
    |     +---------------------- type: 1 = get / notification, 2 = set
    +---------------------------- remote id, hardcoded by the app

Ports:
    7777/udp  speaker: commands are sent here
    7778/udp  controller: replies to commands arrive here (regardless of source port)
    3333/udp  controller: asynchronous notifications from the speaker
    3334/udp  speaker: acknowledgements of notifications
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
import random
import struct

PORT_CONTROL = 7777
PORT_RESULT = 7778
PORT_NOTIFY = 3333
PORT_NOTIFY_ACK = 3334
PORT_LSSDP = 1800       # speaker: LSSDP discovery (Libre); answers M-SEARCH on our PORT_RESULT

# Exactly what the app sends (no trailing blank line). Reply: "HTTP/1.1 200 OK" + header lines, see parse_lssdp.
LSSDP_MSEARCH = b"M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1800\r\nPROTOCOL:Version 1.0"

REMOTE_ID = b"\xaa\xaa"
HEADER_LEN = 10

TYPE_GET = 1
TYPE_SET = 2


class Cmd(IntEnum):
    """Known command ids (names from com.libratone.model.LSSDPNode where known)."""

    VERSION = 5
    SOURCE_STATE = 10       # 7 bytes: [0] mode (MODE_*), [1] change counter (+1 per source/favorite change),
                            # [2] 0x08 = Bluetooth playing; rest unknown
    SOURCE_MODE = 50        # notification carrying byte 0 of SOURCE_STATE (GET returns nothing)
    POWER_MODE = 14         # '0' awake, '1' transitional, '2' sleeping
    TIMER = 15              # sleep timer: SET "2<seconds>" / "F0" cancel / "20" sleep now / "00" wake;
                            # GET -> '2' + remaining seconds (uint16 LE) or ff ff ff ff ff
    PLAY_CONTROL = 40       # PLAY / PAUSE / STOP / NEXT / PREV
    PLAY_STATUS = 51        # '0' playing, '1' stopped, '2' paused, '3'..'5' transitional
    VOLUME = 64             # 0..100 as ASCII
    NAME = 90
    GROUP = 103             # notification only: FREE | GROUPED,LINK x | MASTER,LINK x | SLAVE,LINK x
    BATTERY = 256
    BATTERY_ALT = 257
    CHANNELS = 275          # JSON list of the 5 favorites
    CHANNEL_SAVE = 276      # SET JSON {channel_id (slot), channel_identity, channel_name, channel_type, isPlaying}
    PLAYER_SET = 277        # JSON, used to start a favorite
    PLAYER = 278            # JSON with title/artist/album/cover/source
    GROUP_JOIN = 502        # "LINK <link_id>"
    CHANNEL = 512           # SET '0' stereo / '1' left / '2' right; notification echoes it; GET returns empty
                            # (read it from LSSDP DeviceState instead, 2nd letter S/L/R)
    GROUP_LEAVE = 503       # "LINK <link_id>"
    VOICING = 516           # current voicing id, e.g. V103
    ROOM = 517              # current room placement id, e.g. shelf
    VOICING_SET = 518
    ROOM_SET = 519
    MUTE = 520              # MUTE / UNMUTE; NOT the touch-panel mute (stays UNMUTE), unused by the app
    VOICING_LIST = 524      # JSON list
    ROOM_LIST = 525         # JSON list
    SIGNAL = 529            # "-89,-34,5/5" (last part = bars)
    SSID = 539              # '"Your-WiFi-SSID"' (with quotes)
    SERIAL = 769
    COLOR = 770
    COLOR_SET = 771         # SET '<code>', e.g. 2002 (verified)
    CHARGING = 1284
    USB_TRACK = 1536        # USB: uint32 LE, number of the current track in play order (1, 2, ...); 0 = no stick
    USB_PLAY_MODE = 1537    # USB play mode, GET/SET/notification: '0' no repeat, '2' repeat one (both verified),
                            # '3' repeat all (default), '1' shuffle (guess); acts at the end of a track only
    USB_FILE = 1538         # USB: path of the current file, e.g. /storage/udisk0/<Artist>/<Album>/<NN Title>.flac;
                            # pushed on every track change, '' when the stick is removed
    USB_MOUNTED = 1540      # notification when a stick is mounted: 'LABEL="..." UUID="..." TYPE="vfat"'
    PRIVATE_MODE = 1285     # '1' while muted by holding the touch panel ('private mode'), '0' otherwise; GET + notification


PLAY_CONTROL = {"play": "PLAY", "pause": "PAUSE", "stop": "STOP", "next": "NEXT", "prev": "PREV"}

PLAY_STATUS = {
    "0": "playing",
    "1": "stopped",
    "2": "paused",
    "3": "buffering",
    "4": "buffering",
    "5": "buffering",
}

POWER_SLEEP = "2"

# Commands polled frequently (cheap, change often)
POLL_FAST: tuple[Cmd, ...] = (
    Cmd.SOURCE_STATE,
    Cmd.POWER_MODE,
    Cmd.PLAY_STATUS,
    Cmd.VOLUME,
    Cmd.PLAYER,
    Cmd.VOICING,
    Cmd.TIMER,              # remaining sleep timer, counts down
    Cmd.PRIVATE_MODE,       # touch-panel mute (also pushed as a notification); read-only on the network
)

# Commands polled rarely (identity, lists, slow-changing values)
POLL_SLOW: tuple[Cmd, ...] = (
    Cmd.SERIAL,
    Cmd.NAME,
    Cmd.VERSION,
    Cmd.VOICING_LIST,
    Cmd.ROOM_LIST,
    Cmd.ROOM,
    Cmd.CHANNELS,
    Cmd.BATTERY,
    Cmd.CHARGING,
    Cmd.SIGNAL,
    Cmd.SSID,
    Cmd.COLOR,
    Cmd.USB_FILE,           # also pushed on every track change
)


@dataclass(slots=True)
class Frame:
    ctype: int
    cmd: int
    status: int
    request_id: int
    data: bytes

    @property
    def text(self) -> str:
        return self.data.decode("utf-8", errors="replace").strip("\x00").strip()


def build(cmd: int, data: str | bytes | None = None, ctype: int = TYPE_SET) -> bytes:
    """Build a frame ready to send."""
    if data is None:
        payload = b""
    elif isinstance(data, bytes):
        payload = data
    else:
        payload = str(data).encode("utf-8")
    return (
        REMOTE_ID
        + struct.pack(">BHBHH", ctype, int(cmd), 0, random.randint(1, 0xFFFF), len(payload))
        + payload
    )


def build_get(cmd: int) -> bytes:
    return build(cmd, ctype=TYPE_GET)


def build_ack(frame: Frame) -> bytes:
    """Acknowledgement for a notification, as the app sends it (echoes the command)."""
    return REMOTE_ID + struct.pack(">BHBHH", TYPE_SET, frame.cmd, 0, random.randint(1, 0xFFFF), 0)


def parse(packet: bytes) -> Frame | None:
    """Parse a received frame; returns None for anything that isn't one."""
    if len(packet) < HEADER_LEN or packet[:2] != REMOTE_ID:
        return None
    ctype, cmd, status, request_id, length = struct.unpack(">BHBHH", packet[2:HEADER_LEN])
    data = bytes(packet[HEADER_LEN:HEADER_LEN + length]) if length else bytes(packet[HEADER_LEN:])
    return Frame(ctype=ctype, cmd=cmd, status=status, request_id=request_id, data=data)


@dataclass(slots=True)
class GroupInfo:
    role: str | None        # MASTER | SLAVE | GROUPED | None (free)
    link_id: str | None


def parse_group(text: str) -> GroupInfo | None:
    """Parse a cmd 103 notification. Returns None if the payload isn't understood."""
    s = text.strip().lstrip(":= ")
    if not s:
        return None
    upper = s.upper()
    if upper in ("FREE", "UNGROUPED") or upper.startswith(("UNGROUP", "UNLINK")):
        return GroupInfo(role=None, link_id=None)
    role, sep, rest = s.partition(",")
    if sep and role.upper() in ("MASTER", "SLAVE", "GROUPED") and rest.upper().startswith("LINK "):
        link_id = rest[5:].strip()
        return GroupInfo(role=role.upper(), link_id=link_id or None)
    return None


def parse_lssdp(packet: bytes) -> dict[str, str] | None:
    """Parse an LSSDP reply/notify into its header fields, or None if it isn't one."""
    if not packet.startswith((b"HTTP/1.1 200 OK", b"NOTIFY * HTTP/1.1")):
        return None
    fields: dict[str, str] = {}
    for line in packet.decode("utf-8", errors="replace").replace("\r", "").split("\n")[1:]:
        key, sep, value = line.partition(":")
        if sep:
            fields[key.strip()] = value.strip()
    return fields if "DeviceState" in fields else None


# SOURCE_STATE byte 0 (from packet captures; verified on a Zipp with Spotify, radio favorites, Bluetooth, DLNA and USB)
MODE_STREAM = 0x34      # network streaming, details in PLAYER play_type (e.g. spotify)
MODE_RADIO = 0x3F       # radio favorite (PLAYER isFromChannel / play_identity = favorite number)
MODE_LOCAL = 0x41       # Bluetooth or idle
MODE_SLAVE = 0x3B       # group slave
MODE_DLNA = 0x32        # DLNA/UPnP renderer playing (player JSON stays empty)
MODE_USB = 0x36         # USB stick; stays set after the stick is removed (then USB_FILE is empty)
BT_PLAYING = 0x08       # SOURCE_STATE byte 2 while Bluetooth audio plays


def usb_track_info(path: str) -> dict[str, str | None]:
    """Title/album/artist from a USB file path. '<Artist>/<Album>/<NN Title>.ext' is only a common layout,
    so album/artist are taken from the folders only when there are two of them below the stick's root."""
    parts = [x for x in path.replace("\\", "/").split("/") if x]
    if len(parts) > 1 and parts[0] == "storage" and parts[1].startswith("udisk"):   # mount point
        parts = parts[2:]
    if not parts:
        return {"title": None, "album": None, "artist": None}
    stem = parts[-1].rsplit(".", 1)[0] if "." in parts[-1] else parts[-1]
    title = stem.lstrip("0123456789").lstrip(" .-_") or stem      # '01 Dancing Queen' -> 'Dancing Queen'
    folders = parts[:-1]
    return {
        "title": title,
        "album": folders[-1] if folders else None,
        "artist": folders[-2] if len(folders) >= 2 else None,
    }


def playing_from_lssdp(fields: dict[str, str]) -> bool | None:
    """DeviceState 3rd letter: P = playing, N = not. Right even for Bluetooth, where cmd 51 says paused."""
    parts = fields.get("DeviceState", "").split(",")
    if len(parts) < 3:
        return None
    return {"P": True, "N": False}.get(parts[2].strip().upper())


CHANNELS = {"0": "stereo", "1": "left", "2": "right"}           # cmd 512 values
CHANNEL_CODES = {v: k for k, v in CHANNELS.items()}
LSSDP_CHANNELS = {"S": "stereo", "L": "left", "R": "right"}    # DeviceState 2nd letter


def channel_from_lssdp(fields: dict[str, str]) -> str | None:
    """DeviceState is '<role>,<channel>,<playing>', e.g. 'G,L,N' = grouped, left channel, not playing."""
    parts = fields.get("DeviceState", "").split(",")
    return LSSDP_CHANNELS.get(parts[1].strip().upper()) if len(parts) > 1 else None


def group_from_lssdp(fields: dict[str, str]) -> GroupInfo:
    """DeviceState 'M,..' / 'S,..' / 'G,..' / 'F,..' = master / slave / grouped (linked, roles not assigned
    yet: seen while nothing plays) / free; ZoneID = 'LINK <link id>'.
    Verified with two Zipps (firmware 879), linked while playing, linked while idle and unlinked."""
    state = fields.get("DeviceState", "")[:1].upper()
    zone = fields.get("ZoneID", "")
    link_id = zone[5:].strip() if zone.upper().startswith("LINK ") else (zone.strip() or None)
    role = {"M": "MASTER", "S": "SLAVE", "G": "GROUPED"}.get(state)
    if role is None:
        return GroupInfo(role=None, link_id=None)
    return GroupInfo(role=role, link_id=link_id)


def parse_timer(data: bytes) -> int | None:
    """Defined sleep timer in seconds, or None if no timer is set."""
    if len(data) >= 3 and data[0] == ord("2"):
        return data[1] + data[2] * 256
    return None


def parse_int(text: str) -> int | None:
    try:
        return int(text.strip())
    except (TypeError, ValueError):
        return None
