"""Read-only source checks and verified copies for writeback tasks."""

import hashlib
import os
import re
from contextlib import contextmanager, nullcontext
from pathlib import Path, PureWindowsPath
import shutil
import stat
import sys
import uuid


class CopyError(RuntimeError):
    def __init__(self, message, output=None):
        super().__init__(message)
        self.output = output


def checked_path(path):
    """Reject links and Windows reparse points, including in ancestors."""
    path = Path(os.path.abspath(path))
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise CopyError(f'不允许链接或重解析点：{part}')
    return path


def safe_relative(root, relative):
    if not isinstance(relative, str):
        raise CopyError('文件路径必须是相对路径')
    parts = relative.replace('\\', '/').split('/')
    if (any(not p or p in ('.', '..') or ':' in p or p.endswith(('.', ' '))
            or PureWindowsPath(p).is_reserved() for p in parts)):
        raise CopyError(f'不安全的相对路径：{relative}')
    return checked_path(root.joinpath(*parts))


def overlaps(first, second):
    return first.is_relative_to(second) or second.is_relative_to(first)


def require_complete_map(path):
    path = Path(path).absolute()
    if any(re.fullmatch(r'\.writeback-[0-9a-f]{32}\.INCOMPLETE', part, re.IGNORECASE)
           for part in (*path.parts, *path.resolve().parts)):
        raise CopyError('INCOMPLETE 副本不可用于预检或回写')


def rename_new_directory(source, target):
    """Publish a verified directory without replacing an existing destination."""
    if os.name == 'nt':
        source.rename(target)
        return

    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    old, new = os.fsencode(source), os.fsencode(target)
    if sys.platform.startswith('linux') and hasattr(libc, 'renameat2'):
        rename = libc.renameat2
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                           ctypes.c_char_p, ctypes.c_uint]
        result = rename(-100, old, -100, new, 1)  # AT_FDCWD, RENAME_NOREPLACE
    elif sys.platform == 'darwin' and hasattr(libc, 'renamex_np'):
        rename = libc.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        result = rename(old, new, 4)  # RENAME_EXCL
    else:
        raise CopyError('此平台不支持无覆盖目录发布')
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(target))


@contextmanager
def session_guard(source):
    """Take a nonblocking shared byte-range lock without writing session.lock."""
    path = safe_relative(source, 'session.lock')
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise CopyError('session.lock 不是普通文件')
        handle = path.open('rb')
    except FileNotFoundError:
        yield None
        return
    with handle:
        try:
            if os.name == 'nt':
                import ctypes as ct
                from ctypes import wintypes as wt
                import msvcrt

                class Overlapped(ct.Structure):
                    _fields_ = [('internal', ct.c_size_t), ('high', ct.c_size_t),
                                ('offset', wt.DWORD), ('offset_high', wt.DWORD),
                                ('event', wt.HANDLE)]

                lock = ct.WinDLL('kernel32', use_last_error=True).LockFileEx
                lock.argtypes = [wt.HANDLE, wt.DWORD, wt.DWORD, wt.DWORD,
                                 wt.DWORD, ct.POINTER(Overlapped)]
                lock.restype = wt.BOOL
                region = Overlapped()
                if not lock(msvcrt.get_osfhandle(handle.fileno()), 1, 0,
                            0xffffffff, 0xffffffff, ct.byref(region)):
                    raise ct.WinError(ct.get_last_error())
            else:
                import fcntl
                fcntl.lockf(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as exc:
            raise CopyError('无法锁定 session.lock，请关闭地图后重试') from exc
        yield handle  # Closing this handle releases the lock.


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def directory_identity(path):
    info = checked_path(path).stat()
    if not stat.S_ISDIR(info.st_mode) or not info.st_ino:
        raise CopyError(f'无法确认目录身份：{path}')
    return [info.st_dev, info.st_ino]


def _inventory(root):
    files, directories = {}, set()
    pending = [root]
    while pending:
        directory = checked_path(pending.pop())
        with os.scandir(directory) as children:
            for child in children:
                relative = Path(child.path).relative_to(root).as_posix()
                path = safe_relative(root, relative)
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode):
                    directories.add(relative)
                    pending.append(path)
                elif stat.S_ISREG(info.st_mode):
                    files[relative] = _stamp(info)
                else:
                    raise CopyError(f'不支持的存档文件类型：{relative}')
    return files, directories


def _read_file(path, stamp, output=None, locked_handle=None):
    digest = hashlib.sha256()
    with (nullcontext(locked_handle) if locked_handle is not None else path.open('rb')) as src:
        src.seek(0)
        opened = _stamp(os.fstat(src.fileno()))
        # Windows can report different ctime values through path and fd APIs.
        if opened[:4] != stamp[:4] or _stamp(path.lstat()) != stamp:
            raise CopyError(f'文件在读取前发生变化：{path.name}')
        with (output.open('xb') if output is not None else nullcontext()) as dst:
            for block in iter(lambda: src.read(1024 * 1024), b''):
                digest.update(block)
                if dst is not None:
                    dst.write(block)
        if _stamp(os.fstat(src.fileno())) != opened or _stamp(path.lstat()) != stamp:
            raise CopyError(f'文件在读取时发生变化：{path.name}')
    return digest.hexdigest()


def copy_verified(source, requested_output, *, confirmed_closed=False, on_reserved=None,
                  task_id=None):
    source, requested = checked_path(source), checked_path(requested_output)
    require_complete_map(source)
    require_complete_map(requested)
    if (not source.is_dir() or not requested.parent.is_dir()
            or overlaps(source, requested)):
        raise CopyError('源地图和输出目录不可重叠，且两者的父目录必须存在')
    if not confirmed_closed:
        raise CopyError('请确认已退出该地图或停止服务器，再开始复制')
    output = None
    try:
        with session_guard(source) as lock:
            files, directories = _inventory(source)
            if ('session.lock' in files) != (lock is not None):
                raise CopyError('检查期间地图会话锁发生变化')
            total = sum(info[2] for info in files.values())
            if shutil.disk_usage(requested.parent).free < total:
                raise CopyError(f'磁盘空间不足，至少需要 {total} 字节')
            identifier = uuid.UUID(task_id).hex if task_id is not None else uuid.uuid4().hex
            temporary = requested.parent / f'.writeback-{identifier}.INCOMPLETE'
            temporary.mkdir()
            identity = directory_identity(temporary)
            output = temporary
            if on_reserved is not None:
                on_reserved(output)
            for name in sorted(directories, key=lambda name: name.count('/')):
                safe_relative(output, name).mkdir()
            manifest = {}
            for name, stamp in files.items():
                digest = _read_file(safe_relative(source, name), stamp,
                                    safe_relative(output, name),
                                    lock if name == 'session.lock' else None)
                manifest[name] = {'size': stamp[2], 'sha256': digest}
            copied, copied_dirs = _inventory(output)
            if copied.keys() != files.keys() or copied_dirs != directories:
                raise CopyError('复制后的文件或目录清单不一致')
            for name, info in manifest.items():
                source_digest = _read_file(safe_relative(source, name), files[name],
                                           locked_handle=lock if name == 'session.lock' else None)
                output_digest = _read_file(safe_relative(output, name), copied[name])
                if copied[name][2] != info['size'] or source_digest != info['sha256'] or output_digest != info['sha256']:
                    raise CopyError(f'文件完整性校验失败：{name}')
            if _inventory(source) != (files, directories):
                raise CopyError('复制期间原地图发生变化')
            if _inventory(output) != (copied, copied_dirs):
                raise CopyError('完整性校验期间副本发生变化')
            for number in range(1, 10001):
                candidate = requested if number == 1 else requested.with_name(f'{requested.name} ({number})')
                if overlaps(source, candidate):
                    continue
                try:
                    checked_path(candidate.parent)
                    rename_new_directory(checked_path(output), candidate)
                except FileExistsError:
                    continue
                return candidate, {'files': manifest, 'directories': sorted(directories),
                                   'copy_identity': identity,
                                   'session_lock_acquired': lock is not None}
            raise CopyError('无法分配未使用的输出目录')
    except (OSError, CopyError) as exc:
        raise CopyError(str(exc), output=output) from exc
