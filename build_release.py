"""Build and verify an AD2KiCad release from an explicit file allowlist."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import stat
import sys
import tempfile
import zipfile


MANIFEST_NAME = 'DISTRIBUTION-SHA256.json'
ADDED_FILES = (
    'editor_resave.py',
    'replay_resave.py',
    'project_resave.py',
    'test_editor_resave.py',
    'test_replay_resave.py',
    'test_project_resave.py',
    'ad_source_libraries.py',
    'source_symbols.py',
    'test_ad_source_libraries.py',
    'test_footprint_library_sources.py',
    'test_source_symbols.py',
    'test_conversion_mapping.py',
    'schematic_footprints.py',
    'test_schematic_footprints.py',
    'test_cache_migration.py',
    'RELEASE-NOTES-20261017.zh-CN.md',
    'RELEASE-NOTES-20261024.zh-CN.md',
    'RELEASE-NOTES-20261208.zh-CN.md',
    'RELEASE-NOTES-20261209.zh-CN.md',
    'RELEASE-NOTES-20261209-v8.zh-CN.md',
    'build_release.py',
)
ALLOWED_SUFFIXES = {'.py', '.ps1', '.cmd', '.md'}


def check_unlinked(path):
    """Reject links and Windows reparse points before reading or writing."""
    for item in (path, *path.parents):
        if item.exists() or item.is_symlink():
            info = item.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                raise ValueError('Linked path is not allowed: ' + str(item))


def archive_root(version):
    match = re.fullmatch(r'[0-9]{8}_v([1-9][0-9]*)', version)
    if not match:
        raise ValueError('Version must have the form YYYYMMDD_vN, for example 20261208_v6')
    return 'AD2KiCad_Setup_v' + match.group(1)


def load_names(source_dir):
    manifest_path = source_dir.parent / 'AD2KiCad_Distribution_v2' / MANIFEST_NAME
    if not manifest_path.is_file():
        manifest_path = source_dir / MANIFEST_NAME
    check_unlinked(manifest_path)
    entries = json.loads(manifest_path.read_text(encoding='utf-8-sig'))
    if not isinstance(entries, list) or not entries:
        raise ValueError('The baseline manifest must be a nonempty list')
    names = []
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get('file'), str):
            raise ValueError('Invalid baseline manifest entry')
        name = entry['file']
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', name) or Path(name).suffix not in ALLOWED_SUFFIXES:
            raise ValueError('Invalid allowlist file: ' + name)
        if name.casefold() in seen:
            raise ValueError('Duplicate allowlist file: ' + name)
        names.append(name)
        seen.add(name.casefold())
    for name in ADDED_FILES:
        if name.casefold() not in seen:
            names.append(name)
            seen.add(name.casefold())
    return sorted(names)


def verify_archive(path, root_name, payloads, manifest_bytes):
    """Decompress every member and verify its bytes, size, hash and allowlist."""
    with zipfile.ZipFile(path) as archive:
        expected = {root_name + '/' + name for name in payloads}
        expected.add(root_name + '/' + MANIFEST_NAME)
        actual = archive.namelist()
        if len(actual) != len(expected) or set(actual) != expected:
            raise ValueError('ZIP file list differs from the allowlist')
        bad_member = archive.testzip()
        if bad_member:
            raise ValueError('ZIP CRC failure: ' + bad_member)
        extracted_manifest = archive.read(root_name + '/' + MANIFEST_NAME)
        if extracted_manifest != manifest_bytes:
            raise ValueError('ZIP manifest bytes differ from the generated manifest')
        for entry in json.loads(extracted_manifest):
            name = entry['file']
            data = archive.read(root_name + '/' + name)
            if data != payloads[name] or len(data) != entry['bytes'] or hashlib.sha256(data).hexdigest() != entry['sha256']:
                raise ValueError('ZIP content verification failed: ' + name)


def build_release(source_dir, output_dir, version):
    root_name = archive_root(version)
    source_dir = Path(source_dir).absolute()
    output_dir = Path(output_dir)
    if not output_dir.is_absolute() or '..' in output_dir.parts:
        raise ValueError('Output directory must be an absolute path without .. components')
    check_unlinked(source_dir)
    check_unlinked(output_dir)
    for protected in (source_dir, source_dir.parent / 'AD2KiCad_Distribution_v2'):
        if output_dir == protected or protected in output_dir.parents:
            raise ValueError('Output directory must be outside source and baseline distribution directories')
    if output_dir.exists() and not output_dir.is_dir():
        raise ValueError('Output directory is not a directory: ' + str(output_dir))

    payloads = {}
    for name in load_names(source_dir):
        path = source_dir / name
        check_unlinked(path)
        if not path.is_file():
            raise ValueError('Missing release file: ' + str(path))
        payloads[name] = path.read_bytes()
    entries = [
        {'file': name, 'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
        for name, data in payloads.items()
    ]
    manifest_bytes = (json.dumps(entries, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    stem = 'AD2KiCad_Setup_' + version
    outputs = {
        'archive': output_dir / (stem + '.zip'),
        'manifest': output_dir / (stem + '.manifest.json'),
        'checksum': output_dir / (stem + '.zip.sha256.txt'),
    }
    for path in outputs.values():
        if path.exists() or path.is_symlink():
            raise ValueError('Release output already exists: ' + str(path))
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.ad2kicad-release-', dir=output_dir) as staging:
        staged_zip = Path(staging) / outputs['archive'].name
        with zipfile.ZipFile(staged_zip, 'w') as archive:
            members = dict(payloads)
            members[MANIFEST_NAME] = manifest_bytes
            for name, data in sorted(members.items()):
                info = zipfile.ZipInfo(root_name + '/' + name, date_time=(2020, 1, 1, 0, 0, 0))
                info.external_attr = 0o100644 << 16
                archive.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
        verify_archive(staged_zip, root_name, payloads, manifest_bytes)
        archive_bytes = staged_zip.read_bytes()
        digest = hashlib.sha256(archive_bytes).hexdigest()
        output_bytes = {
            'archive': archive_bytes,
            'manifest': manifest_bytes,
            'checksum': (digest + '  ' + outputs['archive'].name + '\n').encode('ascii'),
        }
        created = []
        try:
            for kind, data in output_bytes.items():
                with outputs[kind].open('xb') as stream:
                    created.append(outputs[kind])
                    stream.write(data)
        except OSError:
            for path in created:
                path.unlink()
            raise
    return outputs, len(entries), digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', required=True, help='Absolute release output directory')
    parser.add_argument('--version', default='20261209_v8', help='Release version in YYYYMMDD_vN form')
    args = parser.parse_args()
    try:
        outputs, count, digest = build_release(Path(__file__).resolve().parent, args.output_dir, args.version)
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        print('ERROR: ' + str(exc), file=sys.stderr)
        return 1
    print('Verified ' + str(count) + ' release files and the ZIP manifest')
    for kind, path in outputs.items():
        print(kind + ': ' + str(path))
    print('SHA256: ' + digest)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
