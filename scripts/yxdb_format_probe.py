"""Byte-level YXDB format analyzer: compare classic (E1) and AMP (E2) files."""
import sys
from pathlib import Path


def hexdump(data: bytes, start: int, length: int, width: int = 32) -> None:
    for offset in range(start, min(len(data), start + length), width):
        chunk = data[offset : offset + width]
        hexpart = " ".join(f"{b:02x}" for b in chunk)
        text = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        print(f"{offset:08x}  {hexpart:<{width * 3}}  {text}")


def summary(path: Path) -> None:
    data = path.read_bytes()
    print(f"\n===== {path.name}  ({len(data)} bytes) =====")
    hexdump(data, 0, 256)
    print("... tail ...")
    tail_start = max(0, len(data) - 160)
    hexdump(data, tail_start, 160)
    # locate known plaintext
    for needle in (b"Alpha", b"Epsilon", b"2024-02-29", b"RecordInfo", b"2024-01-15"):
        positions = []
        start = 0
        while True:
            index = data.find(needle, start)
            if index < 0:
                break
            positions.append(hex(index))
            start = index + 1
        print(f"{needle!r}: {positions or 'NOT FOUND (compressed or encoded)'}")


if __name__ == "__main__":
    for argument in sys.argv[1:]:
        summary(Path(argument))
