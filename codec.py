"""
codec.py — File ↔ PNG encoder/decoder (JPEG-compression resistant)

Encodes data as pure black/white pixels (1 bit per pixel).
Survives Instagram's JPEG recompression at any quality setting.
Capacity: ~142 KB per 1080×1080 chunk.
"""

import struct
from pathlib import Path
from math import ceil

import numpy as np
from PIL import Image

IMG_W       = 1080
IMG_H       = 1080
CAPACITY    = IMG_W * IMG_H
MAGIC       = b'IGFS'
HEADER_BASE = 4 + 4 + 4 + 4      # magic + chunk_idx + total + payload_size
WHITE       = 255
BLACK       = 0
THRESHOLD   = 128


def _bits_to_bytes(bits: np.ndarray) -> bytes:
    padded = np.zeros((len(bits) + 7) // 8 * 8, dtype=np.uint8)
    padded[:len(bits)] = bits
    return np.packbits(padded).tobytes()


def _bytes_to_bits(data: bytes, n_bits: int) -> np.ndarray:
    return np.unpackbits(np.frombuffer(data, dtype=np.uint8))[:n_bits]


def _header_size(filename: str) -> int:
    return HEADER_BASE + len(filename.encode()) + 1


def _max_payload_bytes(filename: str) -> int:
    return (CAPACITY - _header_size(filename) * 8) // 8


def encode(filepath: str | Path, out_dir: str | Path = ".") -> list[Path]:
    """Encode any file into one or more B&W PNG chunks."""
    filepath = Path(filepath)
    out_dir  = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    data    = filepath.read_bytes()
    name    = filepath.name
    max_pay = _max_payload_bytes(name)
    total   = ceil(len(data) / max_pay) if data else 1
    chunks  = [data[i * max_pay:(i + 1) * max_pay] for i in range(total)] or [b'']
    outputs = []

    for idx, payload in enumerate(chunks):
        header = (
            MAGIC
            + struct.pack(">I", idx)
            + struct.pack(">I", total)
            + struct.pack(">I", len(payload))
            + name.encode() + b'\x00'
        )
        blob       = header + payload
        bits       = _bytes_to_bits(blob, len(blob) * 8)
        pixel_bits = np.zeros(CAPACITY, dtype=np.uint8)
        pixel_bits[:len(bits)] = bits

        pixels = np.where(pixel_bits == 1, WHITE, BLACK).astype(np.uint8)
        img    = Image.fromarray(pixels.reshape(IMG_H, IMG_W), mode='L').convert('RGB')
        out    = out_dir / f"{filepath.stem}.chunk{idx}.png"
        img.save(out, format='PNG', compress_level=1)
        outputs.append(out)

    return outputs


def decode(chunk_paths: list[str | Path], out_dir: str | Path = ".") -> Path:
    """Decode one or more PNG chunks back to the original file."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    parsed = []
    for path in chunk_paths:
        arr  = np.array(Image.open(path).convert('L'), dtype=np.uint8)
        bits = (arr.flatten() > THRESHOLD).astype(np.uint8)
        blob = _bits_to_bytes(bits)

        if blob[0:4] != MAGIC:
            raise ValueError(f"{path}: not a valid IGFS chunk")

        idx,   = struct.unpack(">I", blob[4:8])
        total, = struct.unpack(">I", blob[8:12])
        psize, = struct.unpack(">I", blob[12:16])
        null   = blob.index(b'\x00', 16)
        name   = blob[16:null].decode()
        payload = blob[null + 1: null + 1 + psize]
        parsed.append((idx, total, name, payload))

    parsed.sort(key=lambda x: x[0])
    total_expected = parsed[0][1]
    name           = parsed[0][2]

    if len(parsed) != total_expected:
        raise ValueError(f"Expected {total_expected} chunks, got {len(parsed)}")

    out = out_dir / name
    out.write_bytes(b''.join(p[3] for p in parsed))
    return out
