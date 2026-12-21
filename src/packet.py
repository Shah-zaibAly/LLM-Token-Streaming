"""Binary wire format for our UDP token-streaming protocol (PDF section 4.3).

Packet types
------------
PKT_DATA (1)
    Header (!B H I I I B, 16 bytes):
        type            1 byte   (PKT_DATA = 1)
        session_id      2 bytes  identifies run / flow
        seq             4 bytes  monotonic DATA packet sequence number
        send_ts_ms      4 bytes  sender timestamp in ms (mod 2^32)
        first_token_idx 4 bytes  smallest token index in this packet
        token_count     1 byte   number of token entries following
    Each token entry (!H B + payload, 3 bytes + payload):
        delta_idx       2 bytes  token_idx - first_token_idx
        length          1 byte   len(utf8 payload), 0..255
        payload         bytes    UTF-8 token text

PKT_FEEDBACK (2)
    Header (!B H I I H H I I I Q Q, 43 bytes):
        type            1 byte   (PKT_FEEDBACK = 2)
        session_id      2 bytes
        cum_ack         4 bytes  next contiguous token index expected
        highest_seen    4 bytes  highest token index seen (NO_TOKEN if none)
        pkts_received   2 bytes  DATA packets received in last 64-seq window
        pkts_expected   2 bytes  DATA packets expected in last 64-seq window
        buffer_ms       4 bytes  receiver playout buffer in ms of text
        echo_ts_ms      4 bytes  echoed send_ts_ms from triggering/latest DATA
        highest_seq     4 bytes  highest DATA seq received
        token_sack_mask 8 bytes  bit d = token (cum_ack + d) received
        seq_recv_mask   8 bytes  bit d = DATA seq (highest_seq - d) received

PKT_DONE (3)
    Header (!B H I, 7 bytes):
        type            1 byte   (PKT_DONE = 3)
        session_id      2 bytes
        total_tokens    4 bytes  total number of tokens in this session
"""
from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import List, Tuple, Union

PKT_DATA = 1
PKT_FEEDBACK = 2
PKT_DONE = 3

NO_TOKEN = 0xFFFFFFFF
NO_ECHO = 0xFFFFFFFF
_TS_MASK = 0xFFFFFFFF

_DATA_HDR = struct.Struct("!BHIIIB")
_TOKEN_HDR = struct.Struct("!HB")
_FEEDBACK_FMT = struct.Struct("!BHIIHHIIIQQ")
_DONE_FMT = struct.Struct("!BHI")

DATA_HDR_SIZE = _DATA_HDR.size          # 16 bytes
TOKEN_ENTRY_OVERHEAD = _TOKEN_HDR.size  # 3 bytes
FEEDBACK_SIZE = _FEEDBACK_FMT.size      # 43 bytes
DONE_SIZE = _DONE_FMT.size              # 7 bytes


@dataclass(frozen=True)
class DataPacket:
    session_id: int
    seq: int
    send_ts_ms: int
    tokens: List[Tuple[int, bytes]]

    @property
    def first_token_idx(self) -> int:
        return min(idx for idx, _ in self.tokens) if self.tokens else 0


@dataclass(frozen=True)
class FeedbackPacket:
    session_id: int
    cum_ack: int
    highest_seen: int
    pkts_received: int
    pkts_expected: int
    buffer_ms: int
    echo_ts_ms: int
    highest_seq: int
    token_sack_mask: int
    seq_recv_mask: int


@dataclass(frozen=True)
class DonePacket:
    session_id: int
    total_tokens: int


Packet = Union[DataPacket, FeedbackPacket, DonePacket]


def encode_packet(pkt: Packet) -> bytes:
    """Encode a DataPacket, FeedbackPacket, or DonePacket to bytes."""
    if isinstance(pkt, DataPacket):
        if not (0 <= pkt.session_id <= 0xFFFF):
            raise ValueError(f"session_id out of range: {pkt.session_id}")
        if not (0 <= pkt.seq <= 0xFFFFFFFF):
            raise ValueError(f"seq out of range: {pkt.seq}")
        if len(pkt.tokens) > 255:
            raise ValueError(f"too many tokens in packet: {len(pkt.tokens)}")
        first_idx = pkt.first_token_idx
        if not (0 <= first_idx <= 0xFFFFFFFF):
            raise ValueError(f"first_token_idx out of range: {first_idx}")
        parts = [
            _DATA_HDR.pack(
                PKT_DATA,
                pkt.session_id,
                pkt.seq,
                pkt.send_ts_ms & _TS_MASK,
                first_idx,
                len(pkt.tokens),
            )
        ]
        for idx, payload in pkt.tokens:
            delta = idx - first_idx
            if not (0 <= delta <= 0xFFFF):
                raise ValueError(f"token delta_idx out of range: {delta} (idx={idx}, first={first_idx})")
            if not isinstance(payload, (bytes, bytearray)):
                raise TypeError("token payload must be bytes")
            if len(payload) > 255:
                raise ValueError(f"token payload too large: {len(payload)} bytes (max 255)")
            parts.append(_TOKEN_HDR.pack(delta, len(payload)))
            parts.append(bytes(payload))
        return b"".join(parts)

    if isinstance(pkt, FeedbackPacket):
        if not (0 <= pkt.session_id <= 0xFFFF):
            raise ValueError(f"session_id out of range: {pkt.session_id}")
        return _FEEDBACK_FMT.pack(
            PKT_FEEDBACK,
            pkt.session_id,
            pkt.cum_ack & 0xFFFFFFFF,
            pkt.highest_seen & 0xFFFFFFFF,
            min(0xFFFF, max(0, pkt.pkts_received)),
            min(0xFFFF, max(0, pkt.pkts_expected)),
            min(0xFFFFFFFF, max(0, pkt.buffer_ms)),
            pkt.echo_ts_ms & _TS_MASK,
            pkt.highest_seq & 0xFFFFFFFF,
            pkt.token_sack_mask & 0xFFFFFFFFFFFFFFFF,
            pkt.seq_recv_mask & 0xFFFFFFFFFFFFFFFF,
        )

    if isinstance(pkt, DonePacket):
        if not (0 <= pkt.session_id <= 0xFFFF):
            raise ValueError(f"session_id out of range: {pkt.session_id}")
        if not (0 <= pkt.total_tokens <= 0xFFFFFFFF):
            raise ValueError(f"total_tokens out of range: {pkt.total_tokens}")
        return _DONE_FMT.pack(PKT_DONE, pkt.session_id, pkt.total_tokens)

    raise TypeError(f"unsupported packet type: {type(pkt)!r}")


def decode_packet(raw: bytes) -> Packet:
    """Decode bytes into a DataPacket, FeedbackPacket, or DonePacket."""
    if not raw:
        raise ValueError("empty packet")
    ptype = raw[0]

    if ptype == PKT_DATA:
        if len(raw) < DATA_HDR_SIZE:
            raise ValueError(f"truncated DATA header: {len(raw)} bytes")
        _, session_id, seq, send_ts_ms, first_idx, count = _DATA_HDR.unpack_from(raw, 0)
        pos = DATA_HDR_SIZE
        tokens: List[Tuple[int, bytes]] = []
        for _ in range(count):
            if pos + TOKEN_ENTRY_OVERHEAD > len(raw):
                raise ValueError("truncated token entry header")
            delta, length = _TOKEN_HDR.unpack_from(raw, pos)
            pos += TOKEN_ENTRY_OVERHEAD
            if pos + length > len(raw):
                raise ValueError("truncated token payload")
            payload = bytes(raw[pos : pos + length])
            pos += length
            tokens.append((first_idx + delta, payload))
        if pos != len(raw):
            raise ValueError(f"trailing bytes in DATA packet: {len(raw) - pos}")
        return DataPacket(session_id=session_id, seq=seq, send_ts_ms=send_ts_ms, tokens=tokens)

    if ptype == PKT_FEEDBACK:
        if len(raw) != FEEDBACK_SIZE:
            raise ValueError(f"invalid FEEDBACK size: {len(raw)} (expected {FEEDBACK_SIZE})")
        (
            _,
            session_id,
            cum_ack,
            highest_seen,
            pkts_received,
            pkts_expected,
            buffer_ms,
            echo_ts_ms,
            highest_seq,
            token_sack_mask,
            seq_recv_mask,
        ) = _FEEDBACK_FMT.unpack(raw)
        return FeedbackPacket(
            session_id=session_id,
            cum_ack=cum_ack,
            highest_seen=highest_seen,
            pkts_received=pkts_received,
            pkts_expected=pkts_expected,
            buffer_ms=buffer_ms,
            echo_ts_ms=echo_ts_ms,
            highest_seq=highest_seq,
            token_sack_mask=token_sack_mask,
            seq_recv_mask=seq_recv_mask,
        )

    if ptype == PKT_DONE:
        if len(raw) != DONE_SIZE:
            raise ValueError(f"invalid DONE size: {len(raw)} (expected {DONE_SIZE})")
        _, session_id, total_tokens = _DONE_FMT.unpack(raw)
        return DonePacket(session_id=session_id, total_tokens=total_tokens)

    raise ValueError(f"unknown packet type: {ptype}")
