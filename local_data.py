"""Local storage, verified copy migration and narrowly scoped reversible cleanup."""
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import uuid

APP_NAME = 'AXinMinecraftMapTranslator'
DATA_ENV = 'AXIN_TRANSLATOR_DATA_DIR'
PROJECT_ROOT = Path(__file__).resolve().parent
LEGACY_CACHE = PROJECT_ROOT / '.codex-tmp' / 'translation-cache.sqlite3'


def legacy_data_root():
    if os.name == 'nt':
        base = os.getenv('LOCALAPPDATA') or os.getenv('APPDATA') or str(Path.home() / 'AppData/Local')
    else:
        base = os.getenv('XDG_DATA_HOME') or str(Path.home() / '.local/share')
    return Path(base) / APP_NAME


def data_root():
    override = os.getenv(DATA_ENV)
    if override:
        path = Path(override)
        if not path.is_absolute():
            raise ValueError('本地数据目录必须是绝对路径')
        return path.resolve()
    return Path('E:/AXinMinecraftMapTranslator') if os.name == 'nt' else legacy_data_root()


def _checked(path):
    path = Path(path).absolute()
    for part in (path, *path.parents):
        if part.exists() or part.is_symlink():
            info = part.lstat()
            if part.is_symlink() or getattr(info, 'st_file_attributes', 0) & 0x400:
                raise ValueError(f'不接受链接或目录联接：{part.name}')
            if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
                raise ValueError(f'不接受硬链接文件：{part.name}')
    return path.resolve()


def _files(root):
    pending = [Path(root)]
    while pending:
        directory = _checked(pending.pop())
        for path in directory.iterdir():
            path = _checked(path)
            if path.is_dir():
                pending.append(path)
            elif path.is_file():
                yield path


def file_hash(path):
    value = hashlib.sha256()
    with Path(path).open('rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def database_state(connection):
    if connection.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
        raise ValueError('数据库完整性检查未通过')
    tables = [r[0] for r in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    counts = {name: connection.execute('SELECT COUNT(*) FROM "' + name.replace('"', '""') + '"').fetchone()[0]
              for name in tables}
    digest = hashlib.sha256()
    for line in connection.iterdump():
        digest.update(line.encode('utf-8'))
    return dict(tables=counts, content_sha256=digest.hexdigest())


def migrate_data(source, destination):
    """Copy and verify all managed data. Never relocate referenced map copies."""
    source, destination = _checked(source), _checked(destination)
    if not source.is_dir() or source == destination or source in destination.parents or destination in source.parents:
        raise ValueError('迁移目录无效或相互重叠')
    if destination.exists():
        raise FileExistsError('目标目录已存在，未覆盖任何数据')
    files = sorted(_files(source))
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = destination.with_name('.' + destination.name + '-migration-' + uuid.uuid4().hex)
    staging.mkdir()
    report = dict(source=str(source), destination=str(destination), files=[], databases={})
    # Keep failed staging for diagnosis; never delete a pre-existing destination.
    for path in files:
        relative = path.relative_to(source)
        if path.name.endswith(('-wal', '-shm', '-journal')):
            continue
        copied = staging / relative
        copied.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix.lower() in ('.sqlite3', '.sqlite', '.db'):
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as old:
                old.execute('BEGIN')
                before = database_state(old)
                with closing(sqlite3.connect(copied)) as new:
                    old.backup(new)
                    if database_state(new) != before:
                        raise ValueError(f'数据库复制校验不一致：{relative}')
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as current:
                if database_state(current) != before:
                    raise ValueError(f'迁移期间源数据库发生变化：{relative}')
            shutil.copystat(path, copied)
            report['databases'][relative.as_posix()] = before
        else:
            before = file_hash(path)
            shutil.copy2(path, copied)
            if file_hash(copied) != before or file_hash(path) != before:
                raise ValueError(f'文件复制校验不一致：{relative}')
        report['files'].append(relative.as_posix())
    from safe_files import rename_new_directory
    rename_new_directory(staging, destination)
    return report


def cache_scope(map_path=None):
    root = data_root() / 'translation-cache'
    if map_path is None:
        return root / 'general'
    source = os.path.normcase(str(Path(map_path).resolve()))
    identity = hashlib.sha256(source.encode('utf-8')).hexdigest()[:20]
    import re
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', Path(map_path).name).rstrip(' .')[:45] or '地图'
    return root / 'maps' / f'{name}_{identity}'


def cache_paths(map_path=None):
    scope = cache_scope(map_path)
    policy = _read_json(data_root() / 'translation-cache' / 'policy.json')
    info = _read_json(scope / 'map.json')
    legacy = [] if policy.get('legacy_disabled') or info.get('legacy_disabled') else [LEGACY_CACHE]
    return legacy + ([scope / 'cache.sqlite3'] if not scope.exists() or _owned_cache(scope, info) else [])


def prepare_cache_scope(map_path=None):
    scope = _checked(cache_scope(map_path))
    existing = scope.exists()
    info = _read_json(scope / 'map.json')
    if existing and any(scope.iterdir()) and not _owned_cache(scope, info):
        raise ValueError('缓存目录内有其他数据，未写入或移动任何文件')
    scope.mkdir(parents=True, exist_ok=True)
    if not info:
        info = dict(name=Path(map_path).name if map_path else '通用文本',
                    source=str(Path(map_path).resolve()) if map_path else None,
                    kind='translation-cache', version=1)
        _write_json(scope / 'map.json', info)
    return _checked(scope / 'cache.sqlite3')


def _owned_cache(scope, info):
    if info.get('kind') != 'translation-cache' or info.get('version') != 1:
        return False
    source = info.get('source')
    if source is not None and not isinstance(source, str):
        return False
    return scope == cache_scope(source)


def _read_json(path):
    try:
        value = json.loads(Path(path).read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path, value):
    path = _checked(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name('.' + path.name + '-' + uuid.uuid4().hex)
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temporary, path)


def usage(path):
    """File bytes and counts, without following links or entering map copies."""
    path = Path(path)
    if not path.exists():
        return dict(bytes=0, files=0)
    total = count = 0
    pending = [path]
    while pending:
        item = pending.pop()
        try:
            info = item.lstat()
            if item.is_symlink() or getattr(info, 'st_file_attributes', 0) & 0x400:
                continue
            if stat.S_ISDIR(info.st_mode):
                pending.extend(item.iterdir())
            elif stat.S_ISREG(info.st_mode):
                total += info.st_size
                count += 1
        except OSError:
            continue
    return dict(bytes=total, files=count)


def list_caches():
    root = data_root() / 'translation-cache'
    scopes = ([root / 'general'] if (root / 'general').is_dir() else [])
    if (root / 'maps').is_dir():
        scopes += sorted((root / 'maps').iterdir())
    result = []
    for scope in scopes:
        _checked(scope)
        if scope.is_dir():
            info = _read_json(scope / 'map.json')
            if not _owned_cache(scope, info):
                continue
            result.append(dict(kind='cache', path=scope, name=info.get('name', scope.name), **usage(scope)))
    return result


def list_tasks():
    root, result = data_root() / 'writeback', []
    if not root.is_dir():
        return result
    for folder in sorted(root.iterdir()):
        if not folder.is_dir():
            continue
        state, source, copy_path = 'unreadable', '', None
        try:
            database = _checked(folder / 'task.sqlite3')
            with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as db:
                row = db.execute('SELECT state,source,copy_path FROM task LIMIT 1').fetchone()
                if row:
                    state, source, copy_path = row
        except (OSError, ValueError, sqlite3.Error):
            pass
        result.append(dict(kind='task', path=folder, name=f'{Path(source).name or "回写任务"} [{folder.name[:8]}]',
                           state=state, source=source, copy_path=copy_path, **usage(folder)))
    return result


def _quarantine(paths, category):
    root = _checked(data_root())
    paths = [_checked(path) for path in paths]
    for path in paths:
        if category == 'cache':
            permitted = path == root / 'translation-cache/general' or path.parent == root / 'translation-cache/maps'
        elif category == 'reports':
            permitted = path.parent == root / 'translation-runs' and path.suffix == '.json'
        else:
            permitted = False
        if not permitted:
            raise ValueError('配置、校对数据库、任务和地图不在清理范围内')
    destination = root / 'trash' / (category + '-' + uuid.uuid4().hex)
    destination.mkdir(parents=True)
    moved = []
    for path in paths:
        if not path.is_relative_to(root) or path == root:
            raise ValueError('清理对象必须位于本地数据目录内')
        relative = path.relative_to(root)
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(target))
        moved.append(relative.as_posix())
    _write_json(destination / 'cleanup.json', dict(moved=moved))
    return destination


def clear_cache(scope):
    scope = _checked(scope)
    root = _checked(data_root() / 'translation-cache')
    if not (scope == root / 'general' or scope.parent == root / 'maps'):
        raise ValueError('只能清理选中的地图缓存或通用缓存')
    info = _read_json(scope / 'map.json')
    if not _owned_cache(scope, info):
        raise ValueError('不能确认此目录属于翻译缓存，已保留原目录')
    moved = _quarantine([scope], 'cache') if scope.exists() else None
    info['legacy_disabled'] = True
    _write_json(scope / 'map.json', info)
    return moved


def clear_all_caches():
    result = [clear_cache(row['path']) for row in list_caches()]
    _write_json(data_root() / 'translation-cache' / 'policy.json', dict(legacy_disabled=True))
    return result


def reports_before(cutoff):
    if not isinstance(cutoff, date):
        raise ValueError('日期无效')
    root = data_root() / 'translation-runs'
    zone = timezone(timedelta(hours=8))
    return [p for p in sorted(root.glob('*.json'))
            if _checked(p).is_file() and datetime.fromtimestamp(p.stat().st_mtime, zone).date() < cutoff]


def clear_reports(paths, cutoff):
    allowed = set(reports_before(cutoff))
    paths = [Path(path) for path in paths]
    if not paths or not set(paths).issubset(allowed):
        raise ValueError('统计清理范围发生变化，请刷新后重试')
    return _quarantine(paths, 'reports')


def trash_candidates():
    root, result = _checked(data_root() / 'trash'), []
    if not root.exists():
        return result
    for folder in root.iterdir():
        folder = _checked(folder)
        if not folder.is_dir():
            continue
        manifest = _read_json(folder / 'cleanup.json')
        moved = manifest.get('moved', [])
        if not moved or not isinstance(moved, list):
            continue
        expected = {folder / 'cleanup.json'}
        for relative in moved:
            relative = Path(relative)
            if relative.is_absolute() or '..' in relative.parts:
                raise ValueError('清理记录包含越界路径')
            parts = relative.parts
            if parts[:2] in (('translation-cache', 'maps'), ('translation-cache', 'general')):
                scope = folder / relative
                for path in _files(scope):
                    if path.name not in ('map.json', 'cache.sqlite3', 'cache.sqlite3-wal', 'cache.sqlite3-shm'):
                        raise ValueError('清理区含额外文件，需人工检查')
                    expected.add(path)
            elif len(parts) == 2 and parts[0] == 'translation-runs' and relative.suffix == '.json':
                expected.add(folder / relative)
            else:
                raise ValueError('清理区包含受保护类别，已停止')
        if set(_files(folder)) != expected:
            raise ValueError('清理区含额外文件，需人工检查')
        result.append(folder)
    return result


def purge_trash(folders):
    allowed = set(trash_candidates())
    folders = [Path(folder).resolve() for folder in folders]
    if not set(folders).issubset(allowed):
        raise ValueError('清理区内容发生变化，请刷新后重试')
    for folder in folders:
        # Every complete target was checked before any recursive removal.
        if folder.parent != _checked(data_root() / 'trash'):
            raise ValueError('清理区路径无效')
    for folder in folders:
        shutil.rmtree(folder)
