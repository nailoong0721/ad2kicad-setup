"""Regressions for imported PCB references and schematic footprint mapping."""
import json
from pathlib import Path
import tempfile
import unittest

from organize_project import collect_symbols, remap_pcb
from schematic_footprints import pcb_associated_symbol_uuids
from sexpr import parse, quote, semantic


class ConversionMappingTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='ad2kicad-mapping-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root/'input'
        self.output = self.root/'output'
        self.source.mkdir()
        (self.output/'01_Lib').mkdir(parents=True)

    def make_project(self, symbols):
        (self.source/'Main.kicad_pro').write_text('{}\n', encoding='utf-8')
        instances = []
        for index, (reference, footprint) in enumerate(symbols):
            instances.append(
                '(symbol (lib_id "Device:Part") (uuid "instance-' + str(index) + '")'
                ' (property "Reference" ' + json.dumps(reference) + ')'
                ' (property "Footprint" ' + json.dumps(footprint) + '))')
        schematic = ('(kicad_sch (uuid "root-main")\n'
                     ' (lib_symbols (symbol "Device:Part"'
                     ' (property "Reference" "X") (property "Footprint" "")'
                     ' (symbol "Part_0_1")))\n' + '\n'.join(instances) + '\n)\n')
        (self.source/'Main.kicad_sch').write_text(schematic, encoding='utf-8')

    @staticmethod
    def row(reference, old_name, library_id, uuid):
        return {'reference': reference, 'old_name': old_name,
                'library_id': library_id, 'uuid': uuid}

    def collect(self, rows):
        return collect_symbols(self.source, self.output, {'footprint_map': rows}, 'Main')

    def test_single_symbol_keeps_source_name_in_library_units_cache_and_mapping(self):
        self.make_project([('R1', 'PCB:0603'), ('R2', 'PCB:0603')])
        rows = [self.row(ref, '0603', 'AD2Kicad:0603', ref) for ref in ('R1', 'R2')]
        report = self.collect(rows)
        definitions = parse((self.output/'01_Lib'/'AD2Kicad.kicad_sym').read_text('utf-8'))
        symbol, = definitions.children('symbol')
        self.assertEqual(symbol.value(), 'Part')
        self.assertEqual(symbol.child('symbol').value(), 'Part_0_1')
        sheet = parse((self.output/'Main.kicad_sch').read_text('utf-8'))
        cached, = sheet.child('lib_symbols').children('symbol')
        self.assertEqual(cached.value(), 'AD2Kicad:Part')
        self.assertEqual(semantic(symbol)[2:], semantic(cached)[2:])
        self.assertEqual([i.child('lib_id').value() for i in sheet.children('symbol')],
                         ['AD2Kicad:Part'] * 2)
        self.assertEqual([r['lib_id'] for r in report['symbol_map']], ['AD2Kicad:Part'] * 2)

    def test_variants_reserve_source_names_and_survive_instance_reordering(self):
        # R1/R2 share a symbol across packages. R3's different pin needs a
        # variant and Part_0603 already belongs to a distinct source symbol.
        parts = [('Part', 'R1', '0402', 'A'), ('Part', 'R2', '0603', 'A'),
                 ('Part', 'R3', '0603', 'B'), ('Part_0603', 'R4', '0603', 'A'),
                 ('电阻', 'R5', '0603', 'A')]
        (self.source/'Main.kicad_pro').write_text('{}', encoding='utf-8')
        definitions = []
        instances = []
        rows = []
        for name, ref, fp, pin in parts:
            definitions.append('(symbol "' + ref + '" (property "Footprint" "")'
                               ' (symbol "' + ref + '_1_1" (pin (name "' + pin + '"))))')
            instances.append('(symbol (lib_id ' + quote('Import:' + name) + ')'
                             ' (lib_name "' + ref + '") (uuid "' + ref + '")'
                             ' (property "Reference" "' + ref + '") (property "Footprint" ""))')
            rows.append(self.row(ref, fp, 'AD2Kicad:' + fp, ref))
        previous = None
        for order in (instances, list(reversed(instances))):
            (self.source/'Main.kicad_sch').write_text(
                '(kicad_sch (uuid "root") (lib_symbols ' + ' '.join(definitions) +
                ') ' + ' '.join(order) + ')', encoding='utf-8')
            mapping = {r['reference']: r['lib_id'] for r in self.collect(rows)['symbol_map']}
            self.assertEqual(mapping['R1'], 'AD2Kicad:Part')
            self.assertEqual(mapping['R4'], 'AD2Kicad:Part_0603')
            self.assertEqual(mapping['R5'], 'AD2Kicad:电阻')
            self.assertEqual(mapping['R2'], mapping['R1'])
            self.assertEqual(mapping['R3'], 'AD2Kicad:Part_0603_Variant2')
            if previous:
                self.assertEqual(mapping, previous)
            previous = mapping

    def test_duplicate_pcb_only_references_do_not_block_mapped_symbols(self):
        self.make_project([('R1', 'Source:R_0603')])
        report = self.collect([
            self.row('TP +5', 'TP_Hole', 'AD2Kicad:TP_Hole', 'tp-a'),
            self.row('TP +5', 'TP_Hole', 'AD2Kicad:TP_Hole', 'tp-b'),
            self.row('R1', 'R_0603', 'AD2Kicad:R_0603', 'r1'),
        ])
        self.assertEqual([row['footprint'] for row in report['symbol_map']],
                         ['AD2Kicad:R_0603'])

    def test_renamed_reference_maps_when_original_footprint_has_one_library_id(self):
        self.make_project([('TP +5V', 'Schematic:TP_Hole')])
        report = self.collect([
            self.row('TP +5', 'PCB:TP_Hole', 'AD2Kicad:TP_Hole', 'tp-a'),
            self.row('TP1', 'TP_Hole', 'AD2Kicad:TP_Hole', 'tp-b'),
        ])
        self.assertEqual(report['symbol_map'][0]['footprint'], 'AD2Kicad:TP_Hole')

    def test_original_footprint_with_multiple_library_variants_is_rejected(self):
        self.make_project([('TP1', 'Source:TP_Hole')])
        with self.assertRaises(ValueError):
            self.collect([
                self.row('PCB1', 'TP_Hole', 'AD2Kicad:TP_Hole', 'tp-a'),
                self.row('PCB2', 'PCB:TP_Hole', 'AD2Kicad:TP_Hole_variant', 'tp-b'),
            ])

    def test_duplicate_pcb_reference_used_by_schematic_is_rejected(self):
        self.make_project([('TP1', 'Source:TP_Hole')])
        with self.assertRaises(ValueError):
            self.collect([
                self.row('TP1', 'TP_Hole', 'AD2Kicad:TP_Hole', 'tp-a'),
                self.row('TP1', 'TP_Hole', 'AD2Kicad:TP_Hole', 'tp-b'),
            ])

    def test_missing_exact_original_footprint_is_rejected(self):
        self.make_project([('TP1', 'Source:TP_Hole')])
        with self.assertRaises(ValueError):
            self.collect([
                self.row('PCB1', 'TP_Hole_Alternate', 'AD2Kicad:TP_Hole_Alternate', 'tp-a'),
            ])

    def test_reference_mapping_takes_priority_over_original_footprint_variants(self):
        self.make_project([('R1', 'Source:R_0603')])
        report = self.collect([
            self.row('R1', 'R_0603', 'AD2Kicad:R_0603', 'r1'),
            self.row('R2', 'R_0603', 'AD2Kicad:R_0603_variant', 'r2'),
        ])
        self.assertEqual(report['symbol_map'][0]['footprint'], 'AD2Kicad:R_0603')

    def test_input_files_remain_byte_identical(self):
        self.make_project([('TP1', 'Source:TP_Hole')])
        before = {path.name: path.read_bytes() for path in self.source.iterdir()}
        self.collect([self.row('PCB1', 'TP_Hole', 'AD2Kicad:TP_Hole', 'tp-a')])
        self.assertEqual({path.name: path.read_bytes() for path in self.source.iterdir()}, before)

    def test_ambiguous_pcb_variants_use_explicit_import_cache_definition(self):
        self.make_project([('C659_SIGIN_Conditioning_E', 'PIPI_Library:C0603')])
        report = collect_symbols(self.source, self.output, {
            'footprint_map': [
                self.row('C659A', 'C0603', 'AD2Kicad:C0603', 'a'),
                self.row('C659B', 'C0603', 'AD2Kicad:C0603_ReversedPins', 'b'),
            ],
            'schematic_cache_footprints': [
                {'source_name': 'C0603', 'source_ids': ['PIPI_Library:C0603'],
                 'library_id': 'AD2Kicad:C0603_Schematic'}
            ],
        }, 'Main')
        self.assertEqual(report['symbol_map'][0]['footprint'],
                         'AD2Kicad:C0603_Schematic')
        self.assertEqual(report['library_only_schematic_instances'][0]['mapping_basis'],
                         'project_import_cache')

    def test_import_cache_does_not_match_an_unrecorded_source_library(self):
        self.make_project([('C1', 'Other:C0603')])
        with self.assertRaisesRegex(ValueError, 'no unique PCB footprint'):
            collect_symbols(self.source, self.output, {
                'footprint_map': [],
                'schematic_cache_footprints': [
                    {'source_name': 'C0603', 'source_ids': ['PIPI_Library:C0603'],
                     'library_id': 'AD2Kicad:C0603_Schematic'}
                ],
            }, 'Main')

    def test_schematic_only_reference_cannot_borrow_another_known_altium_library(self):
        self.make_project([('C1', 'MissingVendor:C0603')])
        with self.assertRaisesRegex(ValueError, 'no unique PCB footprint'):
            collect_symbols(self.source, self.output, {
                'footprint_map': [self.row('C2', 'RealVendor:C0603', 'AD2Kicad:C0603', 'c2')],
                'footprint_library_sources': [{'library_id': 'AD2Kicad:C0603', 'source_kind': 'altium_pcblib'}],
            }, 'Main')

    def test_repeated_reference_keeps_unassociated_symbols_own_footprint(self):
        self.make_project([('R146', 'Source:2512'), ('R146', 'Source:0603')])
        report = collect_symbols(self.source, self.output, {
            'footprint_map': [self.row('R146', '0603', 'AD2Kicad:0603', 'pcb')],
            'pcb_associated_symbol_uuids': {'R146': ['instance-1']},
            'schematic_cache_footprints': [
                {'source_kind': 'altium_pcblib', 'source_ids': ['Source:2512'],
                 'library_id': 'AD2Kicad:2512_Schematic'}],
        }, 'Main')
        self.assertEqual([row['footprint'] for row in report['symbol_map']],
                         ['AD2Kicad:2512_Schematic', 'AD2Kicad:0603'])
        unplaced, = report['library_only_schematic_instances']
        self.assertEqual((unplaced['uuid'], unplaced['mapping_basis']),
                         ('instance-0', 'altium_pcblib'))

    def resolve_repeated_u1(self, components):
        board = self.source / 'Main.kicad_pcb'
        board.write_text('(kicad_pcb (footprint "Old:Part" (property "Reference" "U1")'
                         ' (sheetfile ' + quote(r'TOP\USB.kicad_sch') + ')))', encoding='utf-8')
        units_by_file = {}
        baselines = {}
        for index, (sheet, units) in enumerate(components):
            units_by_file.setdefault(sheet, set()).update(units)
            baseline = self.source / ('top-' + str(index) + '.xml')
            baseline.write_text('<export><components><comp ref="U1"><property name="Sheetfile"'
                                ' value="' + sheet + '"/><sheetpath tstamps="/path-' + str(index) +
                                '/"/><tstamps>' + ' '.join(units) +
                                '</tstamps></comp></components></export>', encoding='utf-8')
            baselines[baseline.stem + '.kicad_sch'] = baseline
        for sheet, units in units_by_file.items():
            symbols = ['(symbol (uuid ' + quote(unit) + ') (property "Reference" "U1"))'
                       for unit in sorted(units)]
            (self.source / sheet).write_text('(kicad_sch ' + ' '.join(symbols) + ')', encoding='utf-8')
        return pcb_associated_symbol_uuids(self.source, board, baselines,
                                           {'footprint_map': [{'reference': 'U1'}]})

    def test_pcb_sheetfile_resolves_all_units_independent_of_baseline_order(self):
        components = [('MainSP.kicad_sch', ['main-a']), ('USB.kicad_sch', ['usb-a', 'usb-b'])]
        for order in (components, components[::-1]):
            with self.subTest(order=order):
                self.assertEqual(self.resolve_repeated_u1(order), {'U1': ['usb-a', 'usb-b']})

    def test_pcb_sheetfile_rejects_two_components_in_one_file_and_reused_sheet(self):
        for other_unit in ('other', 'usb-a'):
            with self.subTest(other_unit=other_unit), self.assertRaisesRegex(ValueError, 'Duplicate component'):
                self.resolve_repeated_u1([('USB.kicad_sch', ['usb-a']), ('USB.kicad_sch', [other_unit])])

    def remap_fixture(self, duplicate_reference, selected=None, alternate_units='sch-a'):
        board = self.source/'Main.kicad_pcb'
        board.write_text('(kicad_pcb (footprint "Old:R0603" (uuid "pcb-r1")'
                         ' (property "Reference" "R1") (path "/stale")'
                         ' (sheetfile "Main.kicad_sch")))', encoding='utf-8')
        baseline = self.source/'baseline.xml'
        def component(ref, uuid):
            return ('<comp ref="'+ref+'"><sheetpath tstamps="/"/>'
                    '<tstamps>'+uuid+'</tstamps></comp>')
        baseline.write_text('<export><components>' + component('R1', 'sch-r1')
                            + component(duplicate_reference, alternate_units)
                            + component(duplicate_reference, 'sch-b')
                            + '</components></export>', encoding='utf-8')
        report = {'footprint_map': [self.row('R1', 'R0603', 'AD2Kicad:R0603', 'pcb-r1')]}
        if selected is not None:
            report['pcb_associated_symbol_uuids'] = {'R1': selected}
        return remap_pcb(board, self.output/'Main.kicad_pcb', report, {
            'root_uuid': 'root-main', 'symbol_map': [
            {'reference': 'R1', 'uuid': 'sch-r1', 'file': 'Main.kicad_sch'},
            {'reference': duplicate_reference, 'uuid': 'sch-a', 'file': '00_sheet/Other.kicad_sch'}
        ]}, baseline)

    def test_unmatched_duplicate_hierarchy_references_do_not_block_pcb_repair(self):
        repairs = self.remap_fixture('C659_SIGIN_Conditioning_E')
        self.assertEqual(repairs[0]['new'], '/root-main/sch-r1')

    def test_duplicate_baseline_reference_used_by_pcb_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'Duplicate component'):
            self.remap_fixture('R1')

    def test_duplicate_baseline_resolves_to_the_selected_multiunit_component(self):
        repairs = self.remap_fixture('R1', selected=['second-unit'], alternate_units='sch-a second-unit')
        self.assertEqual(repairs[0]['new'], '/root-main/sch-a')
        board = parse((self.output/'Main.kicad_pcb').read_text(encoding='utf-8'))
        self.assertEqual(board.child('footprint').child('sheetfile').value(), '00_sheet/Other.kicad_sch')

    def test_duplicate_baseline_without_a_unique_uuid_match_is_rejected(self):
        for selected, alternate in [(['absent'], 'sch-a'), (['sch-r1'], 'sch-a sch-r1')]:
            with self.subTest(selected=selected), self.assertRaisesRegex(ValueError, 'Duplicate component'):
                self.remap_fixture('R1', selected=selected, alternate_units=alternate)


if __name__ == '__main__':
    unittest.main()
