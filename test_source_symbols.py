from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from organize_project import collect_symbols
from sexpr import edits, parse
from source_symbols import (prepare_symbol_sources, preserve_unit_netlist_values,
                            rotate_instance_fields, source_member_name)


def resistor(name, angle, filter_value):
    # One pin is enough to distinguish all four rotations.
    pos = '1 0 0' if angle == 0 else '0 1 90'
    return (f'(symbol "{name}" (property "Reference" "R") (property "Value" "R") '
            f'(property "Footprint" "0603") (property "ki_fp_filters" "{filter_value}") '
            f'(symbol "{name.rsplit(":",1)[-1]}_1_1" (pin passive line (at {pos}) '
            f'(name "IN") (number "1"))))')


class OriginalSymbolTests(unittest.TestCase):
    def test_matching_named_source_shares_footprints_and_keeps_distinct_libraries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            out = root/'out'
            (out/'01_Lib').mkdir(parents=True)
            (root/'Main.kicad_pro').write_text('{}', 'utf-8')
            registers = []
            ids = []
            defs = []
            for library in ('Parts', 'Others'):
                path = root/(library+'.SchLib')
                path.write_bytes(library.encode())
                registers.append((library,path))
                lid = library+':root_0_R_'+library+'.SchLib'
                ids.append(lid)
                defs.append(resistor(lid,90,'*0603*'))
            catalog = prepare_symbol_sources(registers, 'kicad-cli',root/'audit')
            instances = []
            footprints = []
            for i,(lid,fp) in enumerate(((ids[0],'0603'),(ids[0],'0805'),(ids[1],'0603')),1):
                instances.append(f'(symbol (lib_id "{lid}") (uuid "uuid{i}") (at 1 2 0) '
                                 f'(property "Reference" "R{i}") (property "Value" "{i}K") '
                                 f'(property "Footprint" "Old:{fp}"))')
                footprints.append(dict(reference='R'+str(i), old_name=fp, library_id='AD2Kicad:'+fp,
                                       uuid='pcb'+str(i)))
            (root/'Main.kicad_sch').write_text('(kicad_sch (uuid "root") (lib_symbols '+
                ' '.join(defs)+') '+' '.join(instances)+')', 'utf-8')

            def convert(args, **kwargs):
                Path(args[-2]).write_text('(kicad_symbol_lib '+resistor('R',0,'*0603*')+
                                          ' (symbol "Unused"))','utf-8')
                from subprocess import CompletedProcess
                return CompletedProcess(args,0,'','')

            with patch('source_symbols.subprocess.run', side_effect=convert) as convert_cli:
                result = collect_symbols(root,out,{'footprint_map':footprints},'Main',
                                         source_libraries=catalog)
            self.assertEqual(convert_cli.call_count,2)
            self.assertEqual(result['unique_symbol_count'],2)
            r1,r2,r3 = result['symbol_map']
            self.assertEqual(r1['lib_id'],r2['lib_id'])
            self.assertNotEqual(r1['lib_id'],r3['lib_id'])
            self.assertEqual(r1['source_rotation_degrees'],90)
            self.assertEqual(r1['symbol_source'],'altium_schlib')
            self.assertEqual(Path(r1['source_file']),registers[0][1])
            self.assertEqual(r2['footprint'],'AD2Kicad:0805')
            output=parse((out/'Main.kicad_sch').read_text('utf-8'))
            self.assertEqual(output.children('symbol')[0].child('at').value(3),'90')
            self.assertEqual(output.children('symbol')[0].prop('Value').value(2),'1K')
            self.assertEqual(output.child('lib_symbols').children('symbol')[0].prop('Footprint').value(2),'')

    def test_pin_type_mismatch_and_ambiguous_library_use_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            a,b=root/'First.SchLib', root/'Second.SchLib'
            source=resistor('R',0,'')
            member=parse(source)
            catalog=prepare_symbol_sources([('A',a),('B',b)],'unused',root)
            for path in (a,b):
                catalog.loaded[path]=(source,{'R':[member]},'abc','')
            placed=parse(resistor('R',0,'').replace('pin passive','pin output'))
            match,row=catalog.match('A:R',placed,True)
            self.assertIsNone(match)
            self.assertEqual(row['source_fallback_reason'],'placed_definition_differs')
            match,row=catalog.match('*:root_0_R_*',member,True)
            self.assertIsNone(match)
            self.assertEqual(row['source_fallback_reason'],'ambiguous_source_member')

    def test_rotation_preserves_field_anchor(self):
        instance='(symbol (at 10 20 90) (property "Reference" "R2" (at 11 22 90) (effects (justify right bottom))))'
        result=parse(edits(instance,rotate_instance_fields(parse(instance),270)))
        self.assertEqual(result.child('at').value(3),'0')
        prop=result.prop('Reference')
        self.assertEqual([prop.child('at').value(i) for i in (1,2,3)],['11','22','0'])
        self.assertEqual(prop.child('effects').child('justify').value(),'left')
        self.assertEqual(prop.child('effects').child('justify').value(2),'top')

    def test_multi_unit_reordering_preserves_each_instance(self):
        units=['(symbol (uuid "a") (property "Reference" "K1") (property "Value" "12V"))',
               '(symbol (uuid "z") (property "Reference" "X1") (property "Value" "X"))',
               '(symbol (uuid "b") (property "Reference" "K1") (property "Value" "5V"))']
        sheet='(kicad_sch '+' '.join(units)+')'
        self.assertEqual(preserve_unit_netlist_values(sheet,{'K1':'5V'}),
                         '(kicad_sch '+' '.join([units[2],units[1],units[0]])+')')
        self.assertEqual(source_member_name('AB:root_2_mirrored_CAP_AB.SchLib_0'),'CAP')


if __name__ == '__main__':
    unittest.main()
