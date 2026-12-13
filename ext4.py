# Vmax
"""Minimal read-only ext4 reader for build images: contents, ownership, labels."""

from bisect import bisect_right
from collections import namedtuple
import stat
import struct

Entry = namedtuple("Entry", "mode uid gid label caps size link nlink inode")


class Ext4:
    def __init__(self, path):
        self.file = open(path, "rb")
        self.chunks = self._sparse_chunks()
        sb = self._read(1024, 1024)
        if struct.unpack_from("<H", sb, 56)[0] != 0xEF53:
            raise ValueError(f"Not ext4: {path}")
        self.block = 1024 << struct.unpack_from("<I", sb, 24)[0]
        self.free = struct.unpack_from("<I", sb, 12)[0] * self.block
        self.free_inodes = struct.unpack_from("<I", sb, 16)[0]
        self.per_group = struct.unpack_from("<I", sb, 40)[0]
        self.inode_size = struct.unpack_from("<H", sb, 88)[0]
        incompat, ro_compat = struct.unpack_from("<II", sb, 96)
        # filetype + extents only; anything else (64bit, inline data) is not parsed here
        if incompat & ~0x42:
            raise ValueError(f"Unsupported ext4 features {incompat:#x}: {path}")
        if ro_compat & 0x4000:
            raise ValueError(f"Shared blocks cannot be written in place: {path}")
        first = struct.unpack_from("<I", sb, 20)[0]
        blocks = struct.unpack_from("<I", sb, 4)[0]
        groups = -(-(blocks - first) // struct.unpack_from("<I", sb, 32)[0])
        table = self._read((first + 1) * self.block, groups * 32)
        self.tables = [struct.unpack_from("<I", table, i * 32 + 8)[0] for i in range(groups)]

    def close(self):
        self.file.close()

    def _sparse_chunks(self):
        """Map an Android sparse image as [(start, end, file offset or fill bytes)]."""
        header = self.file.read(28)
        if header[:4] != b"\x3a\xff\x26\xed":
            return None
        head, chunk_head, block, _, count = struct.unpack_from("<HHIII", header, 8)
        chunks, at, start = [], head, 0
        for _ in range(count):
            self.file.seek(at)
            kind, _, blocks, total = struct.unpack("<HHII", self.file.read(12))
            end = start + blocks * block
            if kind == 0xCAC1:
                chunks.append((start, end, at + chunk_head))
            elif kind == 0xCAC2:
                self.file.seek(at + chunk_head)
                chunks.append((start, end, self.file.read(4)))
            elif kind == 0xCAC3:
                chunks.append((start, end, bytes(4)))
            elif kind != 0xCAC4:
                raise ValueError("Unknown sparse chunk")
            at, start = at + total, end
        return chunks

    def _read(self, offset, size):
        if self.chunks is None:
            return self._read_file(offset, size)
        parts = []
        index = bisect_right(self.chunks, offset, key=lambda chunk: chunk[0]) - 1
        while size:
            if index >= len(self.chunks):
                raise ValueError("Truncated image")
            start, end, source = self.chunks[index]
            length = min(size, end - offset)
            if isinstance(source, bytes):
                skip = offset % 4
                parts.append((source * (length // 4 + 2))[skip:skip + length])
            else:
                parts.append(self._read_file(source + offset - start, length))
            offset, size, index = offset + length, size - length, index + 1
        return b"".join(parts)

    def _read_file(self, offset, size):
        self.file.seek(offset)
        data = self.file.read(size)
        if len(data) != size:
            raise ValueError("Truncated image")
        return data

    def _inode(self, number):
        group, index = divmod(number - 1, self.per_group)
        return self._read(self.tables[group] * self.block + index * self.inode_size,
                          self.inode_size)

    def _extents(self, node):
        magic, count, _, depth = struct.unpack_from("<HHHH", node)
        if magic != 0xF30A:
            raise ValueError("Inode without extents")
        for i in range(count):
            at = 12 + i * 12
            if depth:
                low, high = struct.unpack_from("<IH", node, at + 4)
                yield from self._extents(self._read(((high << 32) | low) * self.block, self.block))
            else:
                logical, length, high, low = struct.unpack_from("<IHHI", node, at)
                if length <= 32768:  # longer means unwritten, which reads as zeros
                    yield logical, length, (high << 32) | low

    def _data(self, raw):
        size = struct.unpack_from("<I", raw, 4)[0] | struct.unpack_from("<I", raw, 108)[0] << 32
        data = bytearray(size)
        for logical, length, physical in self._extents(raw[40:100]):
            at = logical * self.block
            want = min(length * self.block, size - at)
            if want > 0:
                data[at:at + want] = self._read(physical * self.block, want)
        return bytes(data)

    def _xattrs(self, raw):
        found = {}

        def parse(buffer, at, base):
            while at + 16 <= len(buffer) and buffer[at:at + 4] != b"\0\0\0\0":
                length, index, offset, _, size = struct.unpack_from("<BBHII", buffer, at)
                name = buffer[at + 16:at + 16 + length].decode()
                found[index, name] = buffer[base + offset:base + offset + size]
                at += (16 + length + 3) & ~3

        start = 128 + struct.unpack_from("<H", raw, 128)[0]
        if raw[start:start + 4] == b"\0\0\2\xea":
            parse(raw, start + 4, start + 4)
        block = struct.unpack_from("<I", raw, 104)[0]
        if block:
            parse(self._read(block * self.block, self.block), 32, 0)
        unknown = set(found) - {(6, "selinux"), (6, "capability")}
        if unknown:
            raise ValueError(f"Unsupported xattrs: {unknown}")
        return found

    def _entry(self, number):
        raw = self._inode(number)
        mode, uid = struct.unpack_from("<HH", raw)
        gid, nlink = struct.unpack_from("<HH", raw, 24)
        uid |= struct.unpack_from("<H", raw, 120)[0] << 16
        gid |= struct.unpack_from("<H", raw, 122)[0] << 16
        size = struct.unpack_from("<I", raw, 4)[0]
        xattrs = self._xattrs(raw)
        link = None
        if stat.S_ISLNK(mode):
            link = (raw[40:40 + size] if size < 60 else self._data(raw)).decode()
        caps = xattrs.get((6, "capability"))
        if caps:
            magic, low, inherit, high, inherit_high = struct.unpack("<5I", caps)
            # set_metadata can only write v2 effective caps without inheritable bits
            if magic != 0x02000001 or inherit or inherit_high:
                raise ValueError("Unsupported capability format")
            caps = high << 32 | low
        return Entry(mode, uid, gid, xattrs.get((6, "selinux"), b"").rstrip(b"\0").decode(),
                     caps or 0, size, link, nlink, number)

    def walk(self):
        """Return {path: Entry} for the whole tree, excluding the root."""
        tree, pending = {}, [("", 2)]
        while pending:
            prefix, number = pending.pop()
            data, at = self._data(self._inode(number)), 0
            while at < len(data):
                child, length, name_length = struct.unpack_from("<IHB", data, at)
                name = data[at + 8:at + 8 + name_length].decode()
                at += length
                if not child or name in (".", "..") or (not prefix and name == "lost+found"):
                    continue
                path = prefix + name
                tree[path] = entry = self._entry(child)
                if stat.S_ISDIR(entry.mode):
                    pending.append((path + "/", child))
        return tree

    def read(self, entry):
        return self._data(self._inode(entry.inode))
