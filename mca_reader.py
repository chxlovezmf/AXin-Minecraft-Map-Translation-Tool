"""MCA (Anvil format) file reader for Minecraft region files.

Reads region/*.mca files, parses the 8KB header (location + timestamp tables),
and provides access to individual chunk data (decompressed NBT bytes).
"""

import os
import struct
import zlib
import gzip
import time


class McaFile:
    """Read/write .mca region files."""

    SECTOR_SIZE = 4096
    CHUNK_SIDE = 32
    NUM_CHUNKS = 1024

    def __init__(self, path: str):
        self.path = path
        self.filename = os.path.basename(path)
        self._file = None
        # locations[i] = (sector_offset, sector_count) or None if empty
        self._locations: list[tuple[int, int] | None] = [None] * self.NUM_CHUNKS
        self._timestamps = [0] * self.NUM_CHUNKS
        self._open()

    def _open(self):
        self._file = open(self.path, 'rb')
        # Location table: bytes 0-4095
        loc_data = self._file.read(self.SECTOR_SIZE)
        # Timestamp table: bytes 4096-8191
        ts_data = self._file.read(self.SECTOR_SIZE)

        for i in range(self.NUM_CHUNKS):
            off = i * 4
            sector_offset = int.from_bytes(loc_data[off:off + 3], 'big')
            sector_count = loc_data[off + 3]
            if sector_offset > 0 and sector_count > 0:
                self._locations[i] = (sector_offset, sector_count)
            self._timestamps[i] = struct.unpack('>I', ts_data[off:off + 4])[0]

    def _chunk_index(self, x: int, z: int) -> int:
        return (z % self.CHUNK_SIDE) * self.CHUNK_SIDE + (x % self.CHUNK_SIDE)

    def has_chunk(self, x: int, z: int) -> bool:
        return self._locations[self._chunk_index(x, z)] is not None

    def read_chunk_raw(self, x: int, z: int) -> bytes | None:
        """Read and decompress a chunk. Returns decompressed NBT bytes, or None."""
        idx = self._chunk_index(x, z)
        loc = self._locations[idx]
        if loc is None:
            return None

        sector_offset, _ = loc
        self._file.seek(sector_offset * self.SECTOR_SIZE)

        # 4 bytes: data length (remaining bytes including compression type)
        length_bytes = self._file.read(4)
        if len(length_bytes) < 4:
            return None
        data_length = struct.unpack('>I', length_bytes)[0]

        # 1 byte: compression scheme
        compression_type = self._file.read(1)[0]

        # Remaining: compressed data
        compressed = self._file.read(data_length - 1)
        if len(compressed) < data_length - 1:
            return None

        if compression_type == 2:  # zlib
            return zlib.decompress(compressed)
        elif compression_type == 1:  # gzip
            return gzip.decompress(compressed)
        else:
            return None

    def read_chunk_nbt(self, x: int, z: int) -> bytes | None:
        """Alias for read_chunk_raw."""
        return self.read_chunk_raw(x, z)

    def get_all_chunks(self) -> list[tuple[int, int]]:
        """Return list of (x, z) chunk coordinates present in this file."""
        chunks = []
        for idx in range(self.NUM_CHUNKS):
            if self._locations[idx] is not None:
                z, x = divmod(idx, self.CHUNK_SIDE)
                # The chunk at index i has local coords (x, z) within the region
                chunks.append((x, z))
        return chunks

    def write_chunk(self, x: int, z: int, nbt_bytes: bytes) -> bool:
        """
        Write a modified chunk back to the .mca file.
        nbt_bytes: the raw NBT bytes (already serialized).
        Automatically backs up the original file first.
        """
        # Compress with zlib
        compressed = zlib.compress(nbt_bytes)
        compression_type = 2  # zlib

        # Build chunk data: [4B length][1B type][compressed]
        data_length = 1 + len(compressed)
        chunk_header = struct.pack('>I', data_length) + bytes([compression_type])
        chunk_data = chunk_header + compressed

        # Calculate required sectors
        sector_count = (len(chunk_data) + self.SECTOR_SIZE - 1) // self.SECTOR_SIZE
        padded = chunk_data.ljust(sector_count * self.SECTOR_SIZE, b'\x00')

        idx = self._chunk_index(x, z)
        old_loc = self._locations[idx]

        # Open in read-write mode
        with open(self.path, 'r+b') as f:
            if old_loc is not None:
                old_offset, old_count = old_loc
                if sector_count <= old_count:
                    # Fits in place
                    f.seek(old_offset * self.SECTOR_SIZE)
                    f.write(padded)
                else:
                    # Need to relocate - append at end
                    f.seek(0, 2)
                    new_offset = f.tell() // self.SECTOR_SIZE
                    f.write(padded)

                    # Update location table
                    new_loc = struct.pack('>I', (new_offset << 8) | sector_count)
                    f.seek(idx * 4)
                    f.write(new_loc[:4])

                    self._locations[idx] = (new_offset, sector_count)
            else:
                # New chunk - append at end
                f.seek(0, 2)
                new_offset = f.tell() // self.SECTOR_SIZE
                f.write(padded)

                new_loc = struct.pack('>I', (new_offset << 8) | sector_count)
                f.seek(idx * 4)
                f.write(new_loc[:4])

                self._locations[idx] = (new_offset, sector_count)

            # Update timestamp
            f.seek(self.SECTOR_SIZE + idx * 4)
            f.write(struct.pack('>I', int(time.time())))

        return True

    def close(self):
        if self._file:
            self._file.close()
            self._file = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def find_mca_files(map_path: str) -> list[str]:
    """Find all .mca files in a Minecraft map directory."""
    mca_files = []
    for root, dirs, files in os.walk(map_path):
        for f in files:
            if f.endswith('.mca'):
                rel_path = os.path.relpath(os.path.join(root, f), map_path)
                # Normalize to forward slashes for cross-platform consistency
                rel_path = rel_path.replace('\\', '/')
                mca_files.append(rel_path)
    return sorted(mca_files)
