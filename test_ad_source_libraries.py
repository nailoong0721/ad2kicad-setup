from pathlib import Path
import tempfile
import unittest

from ad_source_libraries import external_library_hashes, snapshot_source_libraries, source_bindings


class SourceLibrarySnapshotTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = self.root / 'project'
        self.input = self.project / '_ad2kicad_work' / 'input'
        self.input.mkdir(parents=True)
        self.external = self.root / 'source libraries'
        self.external.mkdir()

    def test_selected_source_inherits_project_registration_and_replays_without_original(self):
        local = self.project / 'Lib' / 'Parts.PcbLib'
        local.parent.mkdir()
        local.write_bytes(b'original')
        original = self.external / 'Parts.PcbLib'
        original.write_bytes(b'original')
        (self.input / 'fp-lib-table').write_text(
            '(fp_lib_table (lib (name "ImportedAlias") (type "Altium Designer")'
            ' (uri "${KIPRJMOD}/Lib/Parts.PcbLib")))', encoding='utf-8')
        rows = snapshot_source_libraries(self.project, self.input, self.external)
        bindings = dict(source_bindings(self.input, rows, '.pcblib'))
        self.assertEqual(set(bindings), {'Parts', 'ImportedAlias'})
        self.assertEqual(bindings['ImportedAlias'].read_bytes(), b'original')
        self.assertEqual(len(set(bindings.values())), 1)
        self.assertEqual(external_library_hashes(self.external)['Parts.PcbLib'],
                         next(r['sha256'] for r in rows if r['path'].startswith('external/')))
        original.unlink()
        copy = self.root / 'moved' / 'input'
        copy.mkdir(parents=True)
        before = self.input / 'ad_source_libraries'
        replay = snapshot_source_libraries(copy.parent, copy, preserved_dir=before)
        self.assertEqual(replay, rows)
        self.assertEqual(dict(source_bindings(copy, replay, '.pcblib'))['Parts'].read_bytes(), b'original')
        (before / 'external' / 'Parts.PcbLib').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'hash mismatch'):
            snapshot_source_libraries(copy.parent, self.root, preserved_dir=before)

    def test_distinct_libraries_with_same_filename_and_unrelated_history(self):
        for name in ('a', 'b', 'History'):
            folder = self.external / name
            folder.mkdir()
            (folder / 'Parts.SchLib').write_bytes(name.encode())
        rows = snapshot_source_libraries(self.project, self.input, self.external)
        bindings = source_bindings(self.input, rows, '.schlib')
        self.assertEqual(sorted(path.read_bytes() for _, path in bindings), [b'a', b'b'])

    def test_explicit_empty_source_is_actionable(self):
        with self.assertRaisesRegex(ValueError, 'No .SchLib or .PcbLib'):
            snapshot_source_libraries(self.project, self.input, self.external)

    def test_different_files_with_same_name_keep_their_own_identity(self):
        (self.project / 'Parts.SchLib').write_bytes(b'local')
        (self.external / 'Parts.SchLib').write_bytes(b'other')
        rows = snapshot_source_libraries(self.project, self.input, self.external)
        paths = [path for _, path in source_bindings(self.input, rows, '.schlib')]
        self.assertEqual(sorted(path.read_bytes() for path in paths), [b'local', b'other'])
