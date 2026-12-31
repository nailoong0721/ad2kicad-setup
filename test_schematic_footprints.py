"""Native regressions for independent schematic import-cache footprints."""
import base64
import ctypes
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from schematic_footprints import extend_import_cache


@unittest.skipUnless(importlib.util.find_spec('pcbnew'), 'Run native tests with KiCad Python')
class SchematicFootprintTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='ad2cache-test-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.project = self.root / 'project'
        self.input = self.root / 'input'
        self.output = self.root / 'output' / '01_Lib'
        for folder in (self.project, self.input, self.output):
            folder.mkdir(parents=True)
        self.pcb = self.input / 'Main.kicad_pcb'
        self.pcb.write_text('(kicad_pcb)\n', encoding='utf-8')
        self.report = {
            'source_pcb': str(self.pcb), 'source_sha256': sha256(self.pcb.read_bytes()).hexdigest(),
            'footprint_map': [
                {'reference': 'C1', 'old_name': 'Old:C0603', 'library_id': 'Test:C0603', 'uuid': 'pcb-1'},
                {'reference': 'C2', 'old_name': 'Old:C0603', 'library_id': 'Test:C0603_ReversedPins', 'uuid': 'pcb-2'},
            ],
            'unique_footprint_count': 2, 'unique_footprints': [],
            'model_assets': [], 'collected_model_count': 0,
            'model_reference_count': 13, 'missing_model_count': 7,
            'missing_model_reference_count': 3, 'missing_models': [],
        }
        self.schematic([('C99', 'Old:C0603')])

    def schematic(self, instances):
        text = '(kicad_sch (uuid "main")\n'
        for index, (reference, footprint) in enumerate(instances):
            text += ('(symbol (uuid "sch-' + str(index) + '")'
                     ' (property "Reference" ' + json.dumps(reference) + ')'
                     ' (property "Footprint" ' + json.dumps(footprint) + '))\n')
        (self.input / 'Main.kicad_sch').write_text(text + ')\n', encoding='utf-8')

    def table(self, folders):
        text = '(fp_lib_table (version 7)\n'
        for index, (folder, options) in enumerate(folders):
            text += ('(lib (name "cache' + str(index) + '") (type "KiCad")'
                     ' (uri ' + json.dumps(folder) + ') (options ' + json.dumps(options) + '))\n')
        (self.input / 'fp-lib-table').write_text(text + ')\n', encoding='utf-8')

    def footprint(self, name='C0603', folder='cache.pretty', model='', embedded=''):
        directory = self.project / folder
        directory.mkdir(exist_ok=True)
        text = ('(footprint ' + json.dumps(name) + ' (version 20260206)'
                ' (generator "pcbnew") (layer "F.Cu")'
                ' (property "Reference" "REF**" (at 0 2 0) (layer "F.SilkS")'
                ' (effects (font (size 1 1) (thickness 0.15))))'
                ' (property "Value" "Original" (at 0 -2 0) (layer "F.Fab")'
                ' (effects (font (size 1 1) (thickness 0.15))))'
                ' (fp_rect (start -2 -1) (end 2 1)'
                ' (stroke (width 0.12) (type default)) (fill none) (layer "F.CrtYd"))'
                ' (pad "1" smd rect (at -0.8 0) (size 1 0.8)'
                ' (layers "F.Cu" "F.Paste" "F.Mask"))'
                ' (pad "2" smd roundrect (at 0.8 0) (size 1 0.8)'
                ' (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.2))')
        if model:
            text += (' (model ' + json.dumps(model) + ' (offset (xyz 0.4 0.8 1.2))'
                     ' (scale (xyz 1.1 1.2 1.3)) (rotate (xyz 10 20 30)))')
        path = directory / (name + '.kicad_mod')
        path.write_text(text + embedded + ')\n', encoding='utf-8')
        return path

    def run_extend(self, **kwargs):
        return extend_import_cache(self.input, self.project, self.output, self.report,
                                   'Test', Path('D:/Kicad/bin/kicad-cli.exe'), **kwargs)

    @staticmethod
    def embedded_payload(name, data):
        from model_assets import embedded_checksum
        library = ctypes.CDLL('D:/Kicad/bin/zstd.dll')
        library.ZSTD_compressBound.argtypes = [ctypes.c_size_t]
        library.ZSTD_compressBound.restype = ctypes.c_size_t
        library.ZSTD_compress.argtypes = [ctypes.c_void_p, ctypes.c_size_t,
                                          ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
        library.ZSTD_compress.restype = ctypes.c_size_t
        target = ctypes.create_string_buffer(library.ZSTD_compressBound(len(data)))
        size = library.ZSTD_compress(target, len(target), data, len(data), 3)
        encoded = base64.b64encode(target.raw[:size]).decode('ascii')
        return (' (embedded_files (file (name ' + json.dumps(name) + ') (type other)'
                ' (data |' + encoded + '|) (checksum "' + embedded_checksum(data) + '")))')

    def test_independent_cache_definition_and_provenance(self):
        source = self.footprint()
        original = source.read_bytes()
        self.table([('${KIPRJMOD}/cache.pretty', 'kicad_import_cache=1')])
        inputs = {p.name: p.read_bytes() for p in self.input.iterdir() if p.is_file()}
        pcb_rows = json.loads(json.dumps(self.report['footprint_map']))
        self.run_extend()
        row, = self.report['schematic_cache_footprints']
        self.assertEqual(row['library_id'], 'Test:C0603_Schematic')
        self.assertEqual(row['source_name'], 'C0603')
        self.assertEqual(row['source_ids'], ['Old:C0603'])
        self.assertEqual(row['uuid'], 'import-cache:cache.pretty/C0603.kicad_mod')
        self.assertEqual(row['source_sha256'], sha256(original).hexdigest())
        self.assertEqual((self.input / row['input_relative']).read_bytes(), original)
        self.assertEqual(row['pad_count'], 2)
        self.assertEqual(row['instances'][0]['reference'], 'C99')
        self.assertEqual(self.report['unique_footprint_count'], 3)
        self.assertEqual(self.report['footprint_map'], pcb_rows)
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual({p.name: p.read_bytes() for p in self.input.iterdir() if p.is_file()}, inputs)
        from extract_footprints import geometry_digest
        output = Path(row['library_file']).read_bytes()
        self.assertEqual(geometry_digest(output.decode('utf-8')), row['geometry_sha256'])
        self.assertEqual(sha256(output).hexdigest(), row['library_sha256'])
        self.assertEqual(self.report['missing_model_count'], 7)
        self.assertEqual(self.report['missing_model_reference_count'], 3)
        self.assertEqual(self.report['model_reference_count'], 13)
        self.assertEqual(self.report['schematic_cache_missing_model_count'], 1)

    def test_absent_cache_does_not_guess_a_pcb_variant(self):
        self.run_extend()
        self.assertEqual(self.report['schematic_cache_footprints'], [])
        self.assertEqual(self.report['unique_footprint_count'], 2)

    def altium_libraries(self, *nicknames):
        """Stub the Altium reader and use a real two-pad footprint for native verification."""
        import pcbnew
        from extract_footprints import native_directory, native_path
        member = 'XH_2.5-2P'
        sample = self.footprint(name=member)
        with native_directory(sample.parent.parent):
            footprint = pcbnew.PCB_IO_KICAD_SEXPR().FootprintLoad(native_path(sample.parent), member)
        entries = []
        for nickname in nicknames:
            filename = nickname + '.PcbLib'
            for folder in (self.project, self.input):
                (folder / filename).write_bytes(nickname.encode('ascii'))
            entries.append('(lib (name "' + nickname + '") (type "Altium Designer")'
                           ' (uri "${KIPRJMOD}/' + filename + '") (options ""))')
        (self.input / 'fp-lib-table').write_text(
            '(fp_lib_table (version 7) ' + ' '.join(entries) + ')', encoding='utf-8')
        factory = patch.object(pcbnew.PCB_IO_MGR, 'FindPlugin')
        reader = factory.start().return_value
        self.addCleanup(factory.stop)
        reader.FootprintEnumerate.return_value = [member]
        reader.FootprintLoad.return_value = footprint
        return reader

    def test_altium_import_alias_uses_only_exact_qualified_members(self):
        reader = self.altium_libraries('SMU')
        member = 'XH_2.5-2P'
        alias = 'Main-import-fps:' + member
        self.schematic([('P24', alias), ('P25', 'SMU:' + member),
                        ('P26', 'Other:' + member), ('P27', 'Main-import-fps:xh_2.5-2p')])
        self.run_extend()
        row, = self.report['schematic_cache_footprints']
        self.assertEqual(row['source_kind'], 'altium_pcblib')
        self.assertEqual(row['source_name'], member)
        self.assertEqual(set(row['source_ids']), {alias, 'SMU:' + member})
        self.assertEqual({instance['reference'] for instance in row['instances']}, {'P24', 'P25'})
        self.assertEqual(row['source_relative'], 'SMU.PcbLib')
        library_bytes = (self.project / 'SMU.PcbLib').read_bytes()
        self.assertEqual((self.input / row['input_relative']).read_bytes(), library_bytes)
        self.assertEqual(row['source_sha256'], sha256(library_bytes).hexdigest())
        self.assertEqual(row['pad_count'], 2)
        self.assertTrue(Path(row['library_file']).is_file())
        self.assertEqual([call.args[1] for call in reader.FootprintLoad.call_args_list], [member])

    def test_altium_alias_rejects_same_member_in_two_libraries(self):
        self.altium_libraries('SMU', 'Legacy')
        self.schematic([('P24', 'Main-import-fps:XH_2.5-2P')])
        with self.assertRaisesRegex(ValueError, 'Ambiguous.*XH_2.5-2P'):
            self.run_extend()

    def test_explicit_altium_nickname_selects_one_of_two_libraries(self):
        self.altium_libraries('SMU', 'Legacy')
        self.schematic([('P24', 'SMU:XH_2.5-2P')])
        self.run_extend()
        row, = self.report['schematic_cache_footprints']
        self.assertEqual(row['source_relative'], 'SMU.PcbLib')

    def test_untrusted_and_outside_project_libraries_are_ignored(self):
        self.footprint()
        outside = self.root / 'outside.pretty'
        outside.mkdir()
        (outside / 'C0603.kicad_mod').write_text('(footprint "C0603")', encoding='utf-8')
        self.table([('${KIPRJMOD}/cache.pretty', ''),
                    (str(outside), 'kicad_import_cache=1')])
        self.run_extend()
        self.assertEqual(self.report['schematic_cache_footprints'], [])

    def test_multiple_cache_sources_are_rejected(self):
        self.footprint(folder='one.pretty')
        self.footprint(folder='two.pretty')
        self.table([('${KIPRJMOD}/one.pretty', 'kicad_import_cache=1'),
                    ('${KIPRJMOD}/two.pretty', 'kicad_import_cache=1')])
        with self.assertRaisesRegex(ValueError, 'Ambiguous.*C0603'):
            self.run_extend()

    def test_existing_reference_unique_family_and_power_need_no_supplement(self):
        self.schematic([('C1', 'Old:C0603'), ('R99', 'Old:R0603'), ('#PWR1', 'Old:C0603')])
        self.report['footprint_map'].append({'reference': 'R1', 'old_name': 'R0603',
                                            'library_id': 'Test:R0603', 'uuid': 'r1'})
        self.footprint()
        self.footprint(name='R0603')
        self.table([('${KIPRJMOD}/cache.pretty', 'kicad_import_cache=1')])
        self.run_extend()
        self.assertEqual(self.report['schematic_cache_footprints'], [])

    def test_casefold_collision_is_allocated(self):
        self.footprint()
        self.table([('${KIPRJMOD}/cache.pretty', 'kicad_import_cache=1')])
        pretty = self.output / 'Test.pretty'
        pretty.mkdir()
        (pretty / 'c0603_schematic.kicad_mod').write_text('occupied', encoding='utf-8')
        self.run_extend()
        self.assertEqual(self.report['schematic_cache_footprints'][0]['footprint_name'],
                         'C0603_Schematic_Variant2')

    def test_external_models_deduplicate_and_preserve_native_transforms(self):
        data = b'ISO-10303-21; real fixture asset END-ISO-10303-21;'
        (self.project / 'model.step').write_bytes(data)
        self.footprint(model='${KIPRJMOD}/model.step')
        self.table([('${KIPRJMOD}/cache.pretty', 'kicad_import_cache=1')])
        folder = self.output / 'Test.3dmodels'
        folder.mkdir()
        (folder / 'board.step').write_bytes(data)
        self.report['model_assets'] = [{'path': '01_Lib/Test.3dmodels/board.step',
                                       'sha256': sha256(data).hexdigest(), 'size_bytes': len(data)}]
        self.report['collected_model_count'] = 1
        self.run_extend()
        self.assertEqual(len(self.report['model_assets']), 1)
        row, = self.report['schematic_cache_footprints']
        self.assertEqual(row['model_references'][0]['target'], '${KIPRJMOD}/01_Lib/Test.3dmodels/board.step')
        import pcbnew
        from extract_footprints import native_directory, native_path
        with native_directory(Path(row['library_file']).parent.parent):
            loaded = pcbnew.PCB_IO_KICAD_SEXPR().FootprintLoad(
                native_path(Path(row['library_file']).parent), row['footprint_name'])
        model, = loaded.Models()
        self.assertEqual((model.m_Offset.x, model.m_Offset.y, model.m_Offset.z), (0.4, 0.8, 1.2))
        self.assertEqual((model.m_Scale.x, model.m_Scale.y, model.m_Scale.z), (1.1, 1.2, 1.3))
        self.assertEqual((model.m_Rotation.x, model.m_Rotation.y, model.m_Rotation.z), (10, 20, 30))

    def test_cache_embedded_model_is_collected_from_own_payload(self):
        data = b'embedded cache fixture STEP payload'
        embedded = self.embedded_payload('own.step', data)
        self.footprint(model='kicad-embed://own.step', embedded=embedded)
        self.table([('${KIPRJMOD}/cache.pretty', 'kicad_import_cache=1')])
        self.run_extend()
        row, = self.report['schematic_cache_footprints']
        model, = row['model_references']
        self.assertEqual(model['status'], 'collected')
        self.assertEqual((self.output.parent / model['asset_path']).read_bytes(), data)

    def test_missing_cache_embedding_does_not_borrow_pcb_embedding(self):
        self.pcb.write_text('(kicad_pcb' + self.embedded_payload('board-only.step', b'PCB ONLY')
                            + ')\n', encoding='utf-8')
        self.footprint(model='kicad-embed://board-only.step')
        self.table([('${KIPRJMOD}/cache.pretty', 'kicad_import_cache=1')])
        self.run_extend()
        row, = self.report['schematic_cache_footprints']
        self.assertEqual(row['model_status'], 'missing_assets')
        self.assertEqual(row['model_references'][0]['status'], 'missing')
        self.assertEqual(self.report['schematic_cache_missing_model_reference_count'], 1)

    def test_original_pcb_project_variables_are_used_for_external_models(self):
        (self.project / 'Main.kicad_pro').write_text(
            '{"text_variables":{"CACHE_MODEL":"real.step"}}', encoding='utf-8')
        (self.project / 'real.step').write_bytes(b'project variable model')
        self.footprint(model='${CACHE_MODEL}')
        self.table([('${KIPRJMOD}/cache.pretty', 'kicad_import_cache=1')])
        self.run_extend()
        model, = self.report['schematic_cache_footprints'][0]['model_references']
        self.assertEqual(model['status'], 'collected')
        self.assertEqual((self.output.parent / model['asset_path']).read_bytes(), b'project variable model')

    def test_preserved_models_use_stable_cache_identity(self):
        data = b'verified migration model'
        asset = self.root / 'preserved.step'
        asset.write_bytes(data)
        manifest = self.root / 'preserved.json'
        manifest.write_text(json.dumps({'schema_version': 1, 'entries': [{
            'uuid': 'import-cache:cache.pretty/C0603.kicad_mod', 'index': 0,
            'original': 'missing-after-relocation.step', 'path': str(asset),
            'sha256': sha256(data).hexdigest(),
        }]}), encoding='utf-8')
        self.footprint(model='missing-after-relocation.step')
        self.table([('${KIPRJMOD}/cache.pretty', 'kicad_import_cache=1')])
        self.run_extend(preserved_models=manifest)
        model, = self.report['schematic_cache_footprints'][0]['model_references']
        self.assertEqual(model['status'], 'collected')
        self.assertEqual((self.output.parent / model['asset_path']).read_bytes(), data)
        self.assertEqual(self.report['schematic_cache_new_model_asset_count'], 1)

    def test_all_original_full_footprint_ids_are_explicitly_recorded(self):
        self.schematic([('C99', 'First:C0603'), ('C100', 'Second:C0603')])
        self.footprint()
        self.table([('${KIPRJMOD}/cache.pretty', 'kicad_import_cache=1')])
        self.run_extend()
        row, = self.report['schematic_cache_footprints']
        self.assertEqual(row['source_ids'], ['First:C0603', 'Second:C0603'])
        self.assertEqual(len(row['instances']), 2)

    def test_conflicting_existing_source_snapshot_is_rejected(self):
        self.footprint()
        self.table([('${KIPRJMOD}/cache.pretty', 'kicad_import_cache=1')])
        snapshot = self.input / 'imported_footprints' / 'cache.pretty' / 'C0603.kicad_mod'
        snapshot.parent.mkdir(parents=True)
        snapshot.write_bytes(b'wrong source')
        with self.assertRaisesRegex(ValueError, 'snapshot differs'):
            self.run_extend()


if __name__ == '__main__':
    unittest.main()
