"""Exercise source-first footprint mapping and exact board instance preservation."""
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


@unittest.skipUnless(importlib.util.find_spec('pcbnew'), 'Run native tests with KiCad Python')
class FootprintLibrarySources(unittest.TestCase):
    def setUp(self):
        import pcbnew
        from extract_footprints import native_directory
        self.temporary = tempfile.TemporaryDirectory(prefix='ad2src-')
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.project = root / 'project'
        self.input = root / 'input'
        self.output = root / 'output' / '01_Lib'
        self.project.mkdir()
        self.input.mkdir()
        self.pcb = self.input / 'Main.kicad_pcb'
        self.cache = self.project / 'cache.pretty'
        self.cache.mkdir()
        self.source = self.cache / 'C0603.kicad_mod'
        self.source.write_text('(footprint "C0603" (version 20260206) (generator pcbnew) (layer "F.Cu")'
                               ' (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Mask"))'
                               ' (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Mask")))', encoding='utf-8')
        (self.input / 'fp-lib-table').write_text('(fp_lib_table (lib (name "cache") (type "KiCad")'
                                                  ' (uri "${KIPRJMOD}/cache.pretty") (options "kicad_import_cache=1")))', encoding='utf-8')
        board = pcbnew.BOARD()
        with native_directory(self.project):
            for idx in range(2):
                fp = pcbnew.PCB_IO_KICAD_SEXPR().FootprintLoad('cache.pretty', 'C0603')
                fp.SetFPIDAsString('Parts:C0603')
                fp.SetReference('C' + str(idx + 1))
                fp.SetPosition(pcbnew.VECTOR2I(idx * 5000000, 0))
                if idx:
                    list(fp.Pads())[0].SetSize(pcbnew.VECTOR2I(1100000, 900000))
                board.Add(fp)
            self.library_member = pcbnew.PCB_IO_KICAD_SEXPR().FootprintLoad('cache.pretty', 'C0603')
        with native_directory(self.input):
            self.assertTrue(pcbnew.SaveBoard(self.pcb.name, board))
        (self.input / 'Main.kicad_sch').write_text('(kicad_sch (symbol (uuid sch3)'
                                                  ' (property "Reference" "C3") (property "Footprint" "Parts:C0603")))', encoding='utf-8')

    def convert(self, **kwargs):
        from extract_footprints import extract
        from schematic_footprints import extend_import_cache
        original = self.pcb.read_bytes()
        report = extract(self.pcb, self.output, 'Test', self.project)
        self.assertEqual(report['unique_footprint_count'], 2)
        result = extend_import_cache(self.input, self.project, self.output, report, 'Test', **kwargs)
        self.assertEqual(self.pcb.read_bytes(), original)
        return result

    def test_source_cache_collapses_real_board_variants_and_schematic_duplicates(self):
        result = self.convert()
        self.assertEqual(result['unique_footprint_count'], 1)
        self.assertEqual(result['schematic_cache_footprints'], [])
        self.assertEqual(result['source_footprint_matches'], [{'source_ids': ['Parts:C0603'],
                         'source_kind': 'project_import_cache', 'library_id': 'Test:C0603'}])
        self.assertEqual(set(path.name for path in (self.output / 'Test.pretty').iterdir()), {'C0603.kicad_mod'})
        self.assertEqual({row['library_id'] for row in result['footprint_map']}, {'Test:C0603'})
        modified, = [row for row in result['footprint_map'] if not row['library_functional_match']]
        self.assertEqual(modified['reference'], 'C2')
        self.assertTrue((self.output / modified['archived_variant']).is_file())
        source, = result['footprint_library_sources']
        self.assertEqual((self.input / source['input_relative']).read_bytes(), self.source.read_bytes())

    def test_altium_precedes_cache_and_keeps_verified_snapshot(self):
        import pcbnew
        library = self.input / 'ad_source_libraries' / 'external' / 'Parts.PcbLib'
        library.parent.mkdir(parents=True)
        library.write_bytes(b'original PcbLib snapshot fixture')
        (library.parent.parent / 'index.json').write_text(json.dumps({'libraries': [{
            'path': 'external/Parts.PcbLib', 'original_path': str(self.project / 'Parts.PcbLib'),
            'sha256': sha256(library.read_bytes()).hexdigest()}]}), encoding='utf-8')
        with patch.object(pcbnew.PCB_IO_MGR, 'FindPlugin') as factory:
            reader = factory.return_value
            reader.FootprintEnumerate.return_value = ['unused', 'c0603']
            reader.FootprintLoad.return_value = self.library_member
            result = self.convert(source_libraries=[('RenamedPartsFile', library)])
        reader.FootprintLoad.assert_called_once_with('Parts.PcbLib', 'c0603')
        source, = result['footprint_library_sources']
        self.assertEqual(source['input_relative'], 'ad_source_libraries/external/Parts.PcbLib')
        self.assertEqual(source['source_kind'], 'altium_pcblib')
        self.assertEqual(result['unique_footprint_count'], 1)
        self.assertFalse((self.input / 'imported_footprints').exists())

    def test_qualified_id_never_selects_an_unrelated_external_altium_library(self):
        import pcbnew
        from schematic_footprints import _select_sources
        external = self.input / 'ad_source_libraries' / 'external' / 'OtherVendor.PcbLib'
        external.parent.mkdir(parents=True)
        external.write_bytes(b'stub')
        required = {'C0603': [{'source_footprint': 'MissingVendor:C0603'}]}
        with patch.object(pcbnew.PCB_IO_MGR, 'FindPlugin') as factory:
            factory.return_value.FootprintEnumerate.return_value = ['C0603']
            selected = _select_sources(required, [], [('Other', external)], 'Main-import-fps',
                                       self.project, folded_members=True)
        self.assertEqual(selected, [])
        factory.assert_not_called()

    def test_generic_pcb_uses_the_associated_sheet_library_for_each_reference(self):
        import pcbnew
        from extract_footprints import extract
        from schematic_footprints import extend_import_cache
        self.pcb.write_text(self.pcb.read_text(encoding='utf-8').replace('Parts:C0603', 'Main-import-fps:C0603'), encoding='utf-8')
        original = self.pcb.read_bytes()
        # There are two C1s on separate native top-level sheets. Only chosen-C1 is linked to the board.
        sheets = {'Main.kicad_sch': [('C1', 'chosen-C1', 'Front:C0603'), ('C2', 'chosen-C2', 'Rear:C0603')],
                  'Other.kicad_sch': [('C1', 'other-C1', 'Rear:C0603')]}
        for filename, symbols in sheets.items():
            entries = ['(symbol (uuid ' + uid + ') (property "Reference" "' + ref + '") (property "Footprint" "'
                       + source + '"))' for ref, uid, source in symbols]
            (self.input / filename).write_text('(kicad_sch ' + ' '.join(entries) + ')', encoding='utf-8')
        report = extract(self.pcb, self.output, 'Test', self.project)
        report['pcb_associated_symbol_uuids'] = {'C1': ['chosen-C1']}
        libraries = []
        for nickname in ('Front', 'Rear'):
            path = self.project / (nickname + '_2026.PcbLib')
            path.write_bytes(nickname.encode('ascii'))
            libraries.append((nickname, path))
        with patch.object(pcbnew.PCB_IO_MGR, 'FindPlugin') as factory:
            factory.return_value.FootprintEnumerate.return_value = ['C0603']
            factory.return_value.FootprintLoad.return_value = self.library_member
            result = extend_import_cache(self.input, self.project, self.output, report, 'Test', source_libraries=libraries)
        self.assertEqual(result['unique_footprint_count'], 2)
        mapping = {row['reference']: row['library_source_uuid'] for row in result['footprint_map']}
        self.assertEqual(mapping, {'C1': 'altium-pcblib:Front_2026.PcbLib:C0603',
                                   'C2': 'altium-pcblib:Rear_2026.PcbLib:C0603'})
        self.assertEqual(self.pcb.read_bytes(), original)
        rear, = [row for row in result['footprint_library_sources'] if row['source_name'] == 'C0603' and row['uuid'] == mapping['C2']]
        self.assertEqual([i['uuid'] for i in rear['instances']], ['other-C1'])

    def test_native_zone_roundtrip_omits_only_the_exact_closing_vertex(self):
        from extract_footprints import geometry_digest
        a, b, c, d = '(xy -0.98732 -0.799993)', '(xy -1 -1)', '(xy 1 -1)', '(xy 1 1)'
        def zone(points):
            return ('(footprint "LED" (zone (layers "F.Cu" "B.Cu")'
                    ' (keepout (tracks not_allowed)) (polygon (pts ' + points + '))))')
        outline = a + b + c + d
        expected = geometry_digest(zone(outline))
        self.assertEqual(expected, geometry_digest(zone(outline + a)))
        for changed in (outline + '(xy -0.98732 -0.799992)', a + c + b + d,
                        a + b + b + c + d, a + b + d, outline + a + a):
            with self.subTest(changed=changed):
                self.assertNotEqual(expected, geometry_digest(zone(changed)))
        self.assertNotEqual(expected, geometry_digest(zone(outline).replace('not_allowed', 'allowed')))
        self.assertNotEqual(expected, geometry_digest(zone(outline).replace('B.Cu', 'In1.Cu')))
        self.assertNotEqual(geometry_digest(zone(a + b)), geometry_digest(zone(a + b + a)))
        # Other point lists, including open drawing paths, must stay ordered and complete.
        drawing = '(footprint "LED" (fp_poly (pts {})))'
        self.assertNotEqual(geometry_digest(drawing.format(outline)),
                            geometry_digest(drawing.format(outline + a)))

    def test_precision_and_reversed_numbering_are_separate(self):
        from extract_footprints import canonical, functional_tree, parse_sexpr, variant_suffix
        text = '(footprint "C0603" (pad "1" smd rect (at -0.8 0) (size 0.8 0.9)) (pad "2" smd rect (at 0.8 0) (size 0.8 0.9)) (model "x.step" (offset (xyz -0 0.00007 0))))'
        def compare(value):
            return functional_tree(canonical(parse_sexpr(value), root=True))
        baseline = compare(text)
        almost = compare(text.replace('-0.8 0)', '-0.79999 0)').replace('-0 0.00007', '0 0.00008'))
        self.assertNotEqual(baseline, almost)
        self.assertEqual(baseline, compare(text.replace('-0 0.00007', '0 0.00007')))
        self.assertNotEqual(variant_suffix(baseline, almost, 'C2'), 'ReversedPins')
        swapped = compare(text.replace('"1"', '"X"').replace('"2"', '"1"').replace('"X"', '"2"'))
        self.assertNotEqual(baseline, swapped)
        self.assertEqual(variant_suffix(baseline, swapped, 'C2'), 'ReversedPins')
        self.assertNotEqual(compare(text.replace('size 0.8', 'size 0.79999')), baseline)

    def test_explicit_library_does_not_borrow_a_foreign_cache_member(self):
        import pcbnew
        from schematic_footprints import _select_sources
        foreign = self.project / 'other.pretty'
        foreign.mkdir()
        (foreign / self.source.name).write_bytes(self.source.read_bytes())
        caches = [('PartsCache', self.cache), ('OtherCache', foreign)]
        library = self.project / 'SMU.PcbLib'
        library.write_bytes(b'stub')
        required = {'C0603': [{'source_footprint': 'smu:C0603'}, {'source_footprint': 'partscache:C0603'}]}
        with patch.object(pcbnew.PCB_IO_MGR, 'FindPlugin') as factory:
            factory.return_value.FootprintEnumerate.return_value = ['another member']
            selected = _select_sources(required, caches, [('SMU', library)], 'Main-import-fps', self.project)
        self.assertEqual(selected, [('C0603', [{'source_footprint': 'partscache:C0603'}], self.source, 'project_import_cache')])


if __name__ == '__main__':
    unittest.main()
