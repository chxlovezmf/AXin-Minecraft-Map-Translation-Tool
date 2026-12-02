"""MCA (Anvil format) file reader for Minecraft region files.

Reads region/*.mca files, parses the 8KB header (location + timestamp tables),
and provides access to individual chunk data (decompressed NBT bytes).
"""

import os
import struct
import zlib
import gzip
import time
import hashlib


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
        try:
            self._open()
        except Exception:
            self.close()
            raise

    def _open(self):
        self._file = open(self.path, 'rb')
        # Location table: bytes 0-4095
        loc_data = self._file.read(self.SECTOR_SIZE)
        # Timestamp table: bytes 4096-8191
        ts_data = self._file.read(self.SECTOR_SIZE)
        if len(ts_data) != self.SECTOR_SIZE:
            raise ValueError('MCA 区域头不完整')
        self._location_table = loc_data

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

    def validate_chunk_storage(self, x: int, z: int) -> int:
        """Check the selected MCA slot before a safety preflight reads it."""
        if not (0 <= x < self.CHUNK_SIDE and 0 <= z < self.CHUNK_SIDE):
            raise ValueError('区块槽位超出范围')
        index = self._chunk_index(x, z)
        location = self._locations[index]
        if location is None:
            raise LookupError('区块不存在')
        start, count = location
        if start < 2 or (start + count) * self.SECTOR_SIZE > os.fstat(self._file.fileno()).st_size:
            raise ValueError('区块扇区超出文件范围')
        for other_index, other in enumerate(self._locations):
            if other_index != index and other is not None:
                other_start, other_count = other
                if start < other_start + other_count and other_start < start + count:
                    raise ValueError('区块扇区与其他槽位重叠')
        self._file.seek(start * self.SECTOR_SIZE)
        header = self._file.read(5)
        if len(header) != 5 or not 1 < int.from_bytes(header[:4], 'big') <= count * self.SECTOR_SIZE - 4:
            raise ValueError('区块压缩数据长度无效')
        if header[4] not in (1, 2):
            raise ValueError('区块压缩格式或外部区块不受支持')
        return header[4]

    def validate_region_storage(self, edited_slots):
        """Validate all allocations and fingerprint every untouched slot."""
        size = os.fstat(self._file.fileno()).st_size
        if size % self.SECTOR_SIZE:
            raise ValueError('MCA 文件未按扇区对齐')
        ranges = []
        untouched = {}
        for index, location in enumerate(self._locations):
            raw_location = self._location_table[index * 4:index * 4 + 4]
            z, x = divmod(index, self.CHUNK_SIDE)
            if location is None:
                if any(raw_location):
                    raise ValueError('MCA 槽位的扇区偏移或数量无效')
                untouched[x, z] = (raw_location, self._timestamps[index], None)
                continue
            start, count = location
            end = start + count
            if start < 2 or end * self.SECTOR_SIZE > size:
                raise ValueError('MCA 区块扇区超出文件范围')
            ranges.append((start, end))
            self._file.seek(start * self.SECTOR_SIZE)
            sector_data = self._file.read(count * self.SECTOR_SIZE)
            length = int.from_bytes(sector_data[:4], 'big')
            if len(sector_data) != count * self.SECTOR_SIZE or not 1 <= length <= len(sector_data) - 4:
                raise ValueError('MCA 区块长度无效')
            if length == 1 and not sector_data[4] & 0x80:
                raise ValueError('MCA 内部区块缺少压缩数据')
            if (x, z) not in edited_slots:
                untouched[x, z] = (
                    raw_location, self._timestamps[index], hashlib.sha256(sector_data).digest(),
                )
        end = 2
        for start, next_end in sorted(ranges):
            if start < end:
                raise ValueError('MCA 区块扇区重叠')
            end = next_end
        return untouched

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

    def write_chunk(self, x: int, z: int, nbt_bytes: bytes, *, compression_type=2) -> bool:
        """
        Write a modified chunk back to the .mca file.
        nbt_bytes: the raw NBT bytes (already serialized).
        The caller is responsible for staging and backing up the region.
        """
        if compression_type not in (1, 2):
            raise ValueError('不支持此区块压缩格式')
        compressed = gzip.compress(nbt_bytes, mtime=0) if compression_type == 1 else zlib.compress(nbt_bytes)

        # Build chunk data: [4B length][1B type][compressed]
        data_length = 1 + len(compressed)
        chunk_header = struct.pack('>I', data_length) + bytes([compression_type])
        chunk_data = chunk_header + compressed

        # Calculate required sectors
        sector_count = (len(chunk_data) + self.SECTOR_SIZE - 1) // self.SECTOR_SIZE
        if sector_count > 255:
            raise ValueError('区块超出 MCA 槽位可记录的 255 个扇区')
        padded = chunk_data.ljust(sector_count * self.SECTOR_SIZE, b'\x00')

        idx = self._chunk_index(x, z)
        old_loc = self._locations[idx]

        # Open in read-write mode
        with open(self.path, 'r+b') as f:
            size = f.seek(0, os.SEEK_END)
            if size < 2 * self.SECTOR_SIZE or size % self.SECTOR_SIZE:
                raise ValueError('MCA 文件长度无效')
            new_offset = size // self.SECTOR_SIZE
            if (old_loc is None or sector_count > old_loc[1]) and new_offset > 0xFFFFFF:
                raise ValueError('MCA 扇区偏移超出区域头可记录的范围')
            if old_loc is not None:
                old_offset, old_count = old_loc
                if sector_count <= old_count:
                    # Fits in place
                    f.seek(old_offset * self.SECTOR_SIZE)
                    f.write(padded)
                else:
                    # Need to relocate - append at end
                    f.write(padded)

                    # Update location table
                    new_loc = struct.pack('>I', (new_offset << 8) | sector_count)
                    f.seek(idx * 4)
                    f.write(new_loc[:4])

                    self._locations[idx] = (new_offset, sector_count)
            else:
                # New chunk - append at end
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
