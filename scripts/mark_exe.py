"""Ask Windows to copy a one-file ThirdHand.exe into memory when it is started from a USB drive.

This sets the "removable run from swap" flag in the program's header and corrects the header checksum.
"""
import array
import struct
import sys

RUN_FROM_SWAP = 0x0400  # IMAGE_FILE_REMOVABLE_RUN_FROM_SWAP


def checksum(data, at):
    """The checksum of a Windows program whose checksum field starts at byte "at"."""
    data = data[:at] + bytes(4) + data[at + 4:]
    total = sum(array.array("H", data + bytes(len(data) % 2)))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return total + len(data)


def mark(path):
    with open(path, "r+b") as f:
        data = bytearray(f.read())
        pe = struct.unpack_from("<I", data, 60)[0] if len(data) > 64 else 0
        if data[:2] != b"MZ" or data[pe:pe + 4] != b"PE\0\0":
            raise SystemExit(f"{path} is not a Windows program.")
        flags = struct.unpack_from("<H", data, pe + 22)[0]
        struct.pack_into("<H", data, pe + 22, flags | RUN_FROM_SWAP)
        struct.pack_into("<I", data, pe + 88, checksum(bytes(data), pe + 88))
        for at, size in ((pe + 22, 2), (pe + 88, 4)):
            f.seek(at)
            f.write(data[at:at + size])


if __name__ == "__main__":
    mark(sys.argv[1])
    print("Marked to run from memory when started from a USB drive.")
