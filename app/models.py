"""Request/response models and validation."""
import ipaddress
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from .security import MASK, parse_ntp_server, valid_hostname


class MulticastOut(BaseModel):
    enabled: bool = False
    protocol: Literal["udp", "rtp"] = "udp"   # rtp = RTP/MPEG-TS (PT 33, SMPTE 2022-2 style), no RTCP
    address: str = "239.1.1.1"
    port: int = Field(5000, ge=1, le=65535)
    ttl: int = Field(64, ge=1, le=255)
    iface_ip: str = ""            # egress interface IP ("" = OS routing table)
    # TS bytes per datagram: 1, 4 or 7 TS packets (SMPTE 2022-2). 1316 = 7 x 188 is the largest
    # that fits a 1500-byte MTU without IP fragmentation (1344 B on the wire, 1356 B with RTP).
    pkt_size: Literal[188, 752, 1316] = 1316
    cbr: bool = True              # constant bit rate TS (null-packet stuffing) + evenly paced packets
    muxrate_k: int = Field(0, ge=0)  # CBR rate; 0 = automatic (sized from the file's measured peak)
    dscp: int = Field(0, ge=0, le=63)  # IP DSCP (ToS) for RTP output, e.g. 34 = AF41, 46 = EF

    @field_validator("pkt_size", mode="before")
    @classmethod
    def _pkt(cls, v):
        # older configs may hold another multiple of 188: snap to the nearest allowed size
        try:
            v = int(v)
        except (TypeError, ValueError):
            return 1316
        return 1316 if v > 752 else 752 if v > 188 else 188

    @field_validator("address")
    @classmethod
    def _ip(cls, v: str) -> str:
        ipaddress.IPv4Address(v)
        return v

    @field_validator("iface_ip")
    @classmethod
    def _iface(cls, v: str) -> str:
        if v:
            ipaddress.IPv4Address(v)
        return v


class SrtOut(BaseModel):
    enabled: bool = False
    mode: Literal["listener", "caller"] = "listener"
    host: str = ""                # caller target (listener binds 0.0.0.0)
    port: int = Field(9000, ge=1, le=65535)
    latency_ms: int = Field(200, ge=20, le=10000)
    passphrase: str = ""
    streamid: str = ""

    @field_validator("passphrase")
    @classmethod
    def _pp(cls, v: str) -> str:
        # MASK = "unchanged" (the API never returns stored passphrases); swapped back by the endpoint
        if v and v != MASK and not (10 <= len(v) <= 79):
            raise ValueError("SRT passphrase must be 10-79 characters")
        return v

    @field_validator("host")
    @classmethod
    def _host(cls, v: str) -> str:
        v = v.strip()
        if v and not valid_hostname(v):
            raise ValueError("SRT host must be a host name or IP address")
        return v

    @field_validator("streamid")
    @classmethod
    def _sid(cls, v: str) -> str:
        if len(v) > 512 or any(ord(c) < 32 or ord(c) == 127 for c in v):
            raise ValueError("SRT stream ID must be printable and at most 512 characters")
        return v


class HlsOut(BaseModel):
    enabled: bool = False
    segment_s: int = Field(4, ge=1, le=30)
    list_size: int = Field(6, ge=2, le=60)


class DashOut(BaseModel):
    enabled: bool = False
    segment_s: int = Field(4, ge=1, le=30)
    window: int = Field(6, ge=2, le=60)


class StreamConfig(BaseModel):
    """A file playout: what to play, when, and where to send it."""
    model_config = {"json_schema_extra": {"examples": [{
        "name": "Channel 1 promo loop",
        "file": "promos/ch1.ts",
        "loops": 0,
        "start_at": "2026-10-07T06:00:00-07:00",
        "stop_at": "2026-10-07T23:59:00-07:00",
        "mode": "copy",
        "multicast": {"enabled": True, "protocol": "rtp", "address": "239.1.1.10", "port": 5004,
                      "ttl": 64, "iface_ip": "", "pkt_size": 1316, "cbr": True, "muxrate_k": 0, "dscp": 34},
        "srt": {"enabled": True, "mode": "listener", "port": 9001, "latency_ms": 200},
        "hls": {"enabled": False},
        "dash": {"enabled": False},
    }]}}

    name: str = Field(..., min_length=1, max_length=80, description="Display name")
    file: str = Field(..., min_length=1, description="Path inside the media folder, e.g. `promos/ch1.ts`")
    loops: int = Field(0, ge=0, le=100000, description="How many times to play the file; **0 = loop forever**")
    start_at: Optional[datetime] = Field(None, description=(
        "Scheduled start (ISO 8601 with offset, e.g. `2026-10-07T06:00:00-07:00`). "
        "Leave empty to start immediately when `/start` is called; with a future time `/start` *arms* the stream."))
    stop_at: Optional[datetime] = Field(None, description="Scheduled stop (ISO 8601). Empty = run until the loops finish (or forever)")
    mode: Literal["copy", "transcode"] = Field("copy", description=(
        "`copy`: passthrough, bit-exact, near-zero CPU. `transcode`: re-encode once to H.264/AAC"))
    video_bitrate_k: int = Field(4000, ge=100, le=100000, description="Transcode: video bit rate (kbit/s)")
    audio_bitrate_k: int = Field(128, ge=32, le=640, description="Transcode: audio bit rate (kbit/s)")
    resolution: str = Field("", description="Transcode: output size `WxH`, e.g. `1280x720`; empty = source size")
    preset: Literal["ultrafast", "superfast", "veryfast", "faster", "fast", "medium"] = Field(
        "veryfast", description="Transcode: x264 speed/quality preset")
    deinterlace: bool = Field(False, description="Transcode: deinterlace (bwdif) to progressive at field rate, e.g. 1080i29.97 -> 1080p59.94")
    auto_restart: bool = Field(True, description="Restart automatically (with back-off) if ffmpeg exits with an error")
    multicast: MulticastOut = Field(MulticastOut(), description="Multicast output (UDP or RTP / SMPTE 2022-2)")
    srt: SrtOut = Field(SrtOut(), description="SRT output")
    hls: HlsOut = Field(HlsOut(), description="HLS output, served at `/live/hls/{id}/index.m3u8`")
    dash: DashOut = Field(DashOut(), description="MPEG-DASH output, served at `/live/dash/{id}/manifest.mpd`")

    @field_validator("resolution")
    @classmethod
    def _res(cls, v: str) -> str:
        if v:
            w, _, h = v.lower().partition("x")
            if not (w.isdigit() and h.isdigit()):
                raise ValueError("resolution must look like 1280x720")
            return f"{int(w)}x{int(h)}"
        return v

    @model_validator(mode="after")
    def _check(self):
        if not any(o.enabled for o in (self.multicast, self.srt, self.hls, self.dash)):
            raise ValueError("enable at least one output")
        if self.srt.enabled and self.srt.mode == "caller" and not self.srt.host:
            raise ValueError("SRT caller mode needs a destination host")
        if self.start_at and self.stop_at and self.stop_at <= self.start_at:
            raise ValueError("stop time must be after start time")
        return self

    def output_count(self) -> int:
        return sum(1 for o in (self.multicast, self.srt, self.hls, self.dash) if o.enabled)


class ReplaceRequest(BaseModel):
    """Swap the file a stream plays, now or at a scheduled time. Outputs (addresses, URLs) are kept."""
    model_config = {"json_schema_extra": {"examples": [
        {"file": "promos/ch1-v2.ts", "at": "2026-10-07T12:00:00-07:00", "loops": 0}]}}

    file: str = Field(..., description="New file, path inside the media folder")
    at: Optional[datetime] = Field(None, description="When to switch (ISO 8601). Empty = immediately")
    loops: Optional[int] = Field(None, ge=0, description="New loop count after the switch (0 = forever). Empty = keep current")


class MkdirRequest(BaseModel):
    path: str


# ============================================================ ReStreamer

class RsUdp(BaseModel):
    protocol: Literal["udp", "rtp"] = "udp"   # plain MPEG-TS over UDP, or RTP/MPEG-TS
    address: str = "239.2.2.1"
    port: int = Field(5000, ge=1, le=65535)
    iface_ip: str = ""            # join (input) / egress (output) interface; "" = default route
    ttl: int = Field(64, ge=1, le=255)   # output only
    dscp: int = Field(0, ge=0, le=63)    # output only, RTP: IP DSCP (ToS)
    packets: Literal[1, 4, 7] = 7        # output only, RTP: TS packets per datagram (SMPTE 2022-2)

    @field_validator("packets", mode="before")
    @classmethod
    def _packets(cls, v):
        try:
            v = int(v)
        except (TypeError, ValueError):
            return 7
        return 7 if v > 4 else 4 if v > 1 else 1

    @field_validator("address")
    @classmethod
    def _ip(cls, v: str) -> str:
        ipaddress.IPv4Address(v)
        return v

    @field_validator("iface_ip")
    @classmethod
    def _iface(cls, v: str) -> str:
        if v:
            ipaddress.IPv4Address(v)
        return v


class RsSrt(BaseModel):
    mode: Literal["listener", "caller"] = "listener"
    host: str = ""                # caller target
    port: int = Field(9000, ge=1, le=65535)
    latency_ms: int = Field(200, ge=20, le=10000)
    passphrase: str = ""
    streamid: str = ""

    @field_validator("passphrase")
    @classmethod
    def _pp(cls, v: str) -> str:
        # MASK = "unchanged" (the API never returns stored passphrases); swapped back by the endpoint
        if v and v != MASK and not (10 <= len(v) <= 79):
            raise ValueError("SRT passphrase must be 10-79 characters")
        return v

    @field_validator("host")
    @classmethod
    def _host(cls, v: str) -> str:
        v = v.strip()
        if v and not valid_hostname(v):
            raise ValueError("SRT host must be a host name or IP address")
        return v

    @field_validator("streamid")
    @classmethod
    def _sid(cls, v: str) -> str:
        if len(v) > 512 or any(ord(c) < 32 or ord(c) == 127 for c in v):
            raise ValueError("SRT stream ID must be printable and at most 512 characters")
        return v


class RsInput(BaseModel):
    type: Literal["hls", "dash", "srt", "udp"] = "hls"
    url: str = ""                 # hls / dash
    srt: RsSrt = RsSrt(mode="caller")
    udp: RsUdp = RsUdp()


class RsOutput(BaseModel):
    type: Literal["udp", "srt"] = "udp"
    udp: RsUdp = RsUdp()
    srt: RsSrt = RsSrt()


class RestreamConfig(BaseModel):
    """A live input forwarded to a live output (HLS/DASH/SRT/multicast in -> multicast/SRT out)."""
    model_config = {"json_schema_extra": {"examples": [{
        "name": "Network feed to plant",
        "input": {"type": "hls", "url": "https://example.com/live/master.m3u8"},
        "output": {"type": "udp", "udp": {"protocol": "rtp", "address": "239.2.2.20", "port": 5004,
                                          "ttl": 64, "iface_ip": "", "dscp": 34, "packets": 7}},
        "expected_mbps": 10,
    }]}}

    name: str = Field(..., min_length=1, max_length=80)
    input: RsInput
    output: RsOutput
    expected_mbps: float = Field(10, gt=0, le=1000)   # budget when the bitrate can't be probed

    @model_validator(mode="after")
    def _check(self):
        i, o = self.input, self.output
        if i.type in ("hls", "dash"):
            if not i.url.lower().startswith(("http://", "https://")):
                raise ValueError("HLS/DASH input needs an http(s):// URL")
        if i.type == "srt" and i.srt.mode == "caller" and not i.srt.host:
            raise ValueError("SRT caller input needs a source host")
        if o.type == "srt" and o.srt.mode == "caller" and not o.srt.host:
            raise ValueError("SRT caller output needs a destination host")
        if (i.type == "udp" and o.type == "udp"
                and (i.udp.address, i.udp.port) == (o.udp.address, o.udp.port)):
            raise ValueError("output group/port must differ from the input")
        if (i.type == "srt" and o.type == "srt" and i.srt.mode == o.srt.mode == "listener"
                and i.srt.port == o.srt.port):
            raise ValueError("SRT input and output listener ports must differ")
        return self



# ============================================================ small API request bodies

class AnalysisToggle(BaseModel):
    enabled: bool = Field(..., description="Turn stream analysis on or off")


class ProbeRequest(BaseModel):
    url: str = Field(..., description="HLS (.m3u8) or DASH (.mpd) manifest URL")


class NtpSettings(BaseModel):
    model_config = {"json_schema_extra": {"examples": [
        {"enabled": True, "primary": "time.example.com", "backup": "pool.ntp.org", "mode": "sync", "max_offset_ms": 100}]}}
    enabled: bool = False
    primary: str = Field("", description="Primary NTP server, `host` or `host:port`")
    backup: str = Field("", description="Backup NTP server")
    mode: Literal["sync", "monitor"] = Field("monitor", description="`sync` sets the host clock (needs SYS_TIME); `monitor` only measures")
    max_offset_ms: int = Field(100, ge=1, le=3_600_000, description="Alarm threshold for clock offset (ms)")

    @field_validator("primary", "backup")
    @classmethod
    def _server(cls, v: str) -> str:
        v = v.strip()
        if v:
            parse_ntp_server(v)
        return v


class BackupSettings(BaseModel):
    """Remote backup target. Omitted fields keep their current value; secrets are write-only."""
    model_config = {"json_schema_extra": {"examples": [
        {"host": "backup.example.com", "port": 22, "user": "streamcaster", "path": "streamcaster-backups",
         "auth": "key", "include_media": False, "include_certs": True, "encrypt": True,
         "passphrase": "a long secret phrase", "schedule": "daily", "time": "02:00", "keep": 14}]}}
    host: Optional[str] = None
    port: Optional[int] = Field(None, ge=1, le=65535)
    user: Optional[str] = None
    path: Optional[str] = Field(None, description="Remote folder (relative to the user's home or absolute)")
    auth: Optional[Literal["key", "password"]] = Field(None, description="`key` (Ed25519, recommended) or `password`")
    password: Optional[str] = Field(None, description="SSH password (write-only)")
    clear_password: Optional[bool] = None
    include_media: Optional[bool] = None
    include_certs: Optional[bool] = None
    encrypt: Optional[bool] = Field(None, description="AES-256 encryption at rest")
    passphrase: Optional[str] = Field(None, description="Encryption passphrase, min. 10 characters (write-only)")
    clear_passphrase: Optional[bool] = None
    schedule: Optional[Literal["off", "daily", "interval"]] = None
    time: Optional[str] = Field(None, description="Daily backup time, `HH:MM` (container time zone)")
    interval_h: Optional[int] = Field(None, ge=1, le=168)
    keep: Optional[int] = Field(None, ge=1, le=1000, description="How many backups to keep on the server")


class TrustRequest(BaseModel):
    lines: list[str] = Field(..., description="Host key lines exactly as returned by `/api/backup/keyscan`")


class RestoreRequest(BaseModel):
    name: str = Field(..., description="Backup file name as listed by `/api/backup/remote`")
    parts: list[Literal["config", "certs", "media"]] = Field(["config"], description="What to restore")
    passphrase: str = Field("", description="Passphrase for an encrypted backup (empty = use the saved one)")
