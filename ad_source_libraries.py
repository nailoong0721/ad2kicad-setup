"""Discover Altium source libraries and keep a portable, hash-checked input snapshot."""
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from sexpr import parse


EXTENSIONS = {'.pcblib', '.schlib'}
PROJECT_LIBRARY_DIRS = {'lib', 'libs', 'library', 'libraries'}


def _unlinked(path):
    for part in (path, *path.parents):
        if part.is_symlink() or (part.exists() and getattr(part.lstat(), 'st_file_attributes', 0) &
                                 stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError('Linked Altium library path: ' + str(part))


def _library_files(directory):
    directory = Path(directory).absolute()
    _unlinked(directory)
    if not directory.is_dir():
        raise ValueError('AD source library directory does not exist: ' + str(directory))
    def raise_error(error):
        raise error
    for base, dirs, files in os.walk(directory, onerror=raise_error):
        dirs[:] = sorted(d for d in dirs if not d.startswith('.') and d.casefold() not in
                         {'_ad2kicad_work', '01_lib', 'history', '__previews'})
        for d in dirs:
            _unlinked(Path(base) / d)
        for name in sorted(files):
            path = Path(base) / name
            if path.suffix.lower() in EXTENSIONS:
                _unlinked(path)
                yield path


def external_library_hashes(directory):
    directory = Path(directory).absolute()
    return {p.relative_to(directory).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in _library_files(directory)}


def _project_files(project, input_dir, external):
    files = defaultdict(set)
    for p in project.iterdir():
        if p.is_file() and p.suffix.lower() in EXTENSIONS:
            files[p].add(p.stem)
        elif p.is_dir() and p.name.casefold() in PROJECT_LIBRARY_DIRS:
            for member in _library_files(p):
                files[member].add(member.stem)
    for table_name in ('sym-lib-table', 'fp-lib-table'):
        table = input_dir / table_name
        if not table.is_file():
            continue
        for lib in parse(table.read_text(encoding='utf-8-sig')).children('lib'):
            uri, name, kind = (lib.child(k) for k in ('uri', 'name', 'type'))
            if (not uri or not name or not kind or not kind.value().lower().startswith('altium')
                    or lib.child('disabled') is not None):
                continue
            value = uri.value().replace('${KIPRJMOD}', str(project)).replace('\\', '/')
            if re.search(r'\$\{|\$\(|%[^%]+%|://', value) or value.startswith('//'):
                continue
            path = Path(os.path.abspath(project / value))
            if path.suffix.lower() not in EXTENSIONS:
                continue
            if path.is_relative_to(project) or (external and path.is_relative_to(external)):
                _unlinked(path)
                if path.is_file():
                    files[path].update((name.value(), path.stem))
    return files


def snapshot_source_libraries(project, input_dir, source_library_dir=None, preserved_dir=None):
    project, input_dir = Path(project).absolute(), Path(input_dir).absolute()
    external = Path(source_library_dir).absolute() if source_library_dir else None
    target = input_dir / 'ad_source_libraries'
    target.mkdir()
    records = {}

    def store(relative, source, aliases, original, expected=None):
        relative = Path(relative)
        if (relative.is_absolute() or relative.drive or '..' in relative.parts
                or len(relative.parts) < 2 or relative.parts[0] not in ('project', 'external')
                or relative.suffix.lower() not in EXTENSIONS):
            raise ValueError('Invalid snapshot member: ' + str(relative))
        _unlinked(source)
        data = source.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if expected and digest != expected:
            raise ValueError('Altium library snapshot hash mismatch: ' + str(source))
        key = relative.as_posix()
        if key in records and records[key]['sha256'] != digest:
            raise ValueError('Conflicting source library snapshots: ' + key)
        output = target / relative
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(data)
        names = set(aliases)
        if key in records:
            names.update(records[key]['aliases'])
            original = records[key]['original_path']
        records[key] = dict(path=key, aliases=sorted(names), original_path=str(original), sha256=digest)

    if preserved_dir:
        preserved = Path(preserved_dir).absolute()
        _unlinked(preserved / 'index.json')
        for row in json.loads((preserved / 'index.json').read_text(encoding='utf-8'))['libraries']:
            rel = Path(row['path'])
            if external and rel.parts[:1] == ('external',):
                continue
            store(rel, preserved / rel, row['aliases'], row['original_path'], row['sha256'])
    files = _project_files(project, input_dir, external)
    if external:
        selected = list(_library_files(external))
        if not selected:
            raise ValueError('No .SchLib or .PcbLib found in selected directory: ' + str(external))
        for path in selected:
            files[path].add(path.stem)
    for path, aliases in sorted(files.items()):
        if external and path.is_relative_to(external):
            relative = Path('external') / path.relative_to(external)
        else:
            relative = Path('project') / path.relative_to(project)
        store(relative, path, aliases, path)
    rows = sorted(records.values(), key=lambda row: row['path'])
    (target / 'index.json').write_text(json.dumps({'libraries': rows}, ensure_ascii=False, indent=2) + '\n',
                                       encoding='utf-8')
    return rows


def source_bindings(input_dir, records, suffix):
    """Recognize identical project/external copies without conflating distinct files."""
    base = Path(input_dir) / 'ad_source_libraries'
    by_name = defaultdict(list)
    for row in records:
        path = Path(row['path'])
        if path.suffix.lower() == suffix:
            by_name[path.name.casefold()].append(row)
    bindings = []
    for rows in by_name.values():
        external = [r for r in rows if r['path'].startswith('external/')]
        local = [r for r in rows if r not in external]
        if len(external) == 1 and len(local) == 1 and external[0]['sha256'] == local[0]['sha256']:
            bindings.extend((alias, base / external[0]['path'])
                            for alias in sorted(set(external[0]['aliases']) | set(local[0]['aliases'])))
        else:
            bindings.extend((alias, base / row['path']) for row in rows for alias in row['aliases'])
    return bindings
