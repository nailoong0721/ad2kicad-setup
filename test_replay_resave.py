import unittest

from replay_resave import apply_schematic_resave
from sexpr import parse


class ReplaySaveTests(unittest.TestCase):
    def test_replay_keeps_rebuilt_symbols_and_their_field_orientation(self):
        text = '''(kicad_sch (uuid "root")
          (sheet (uuid "instance") (property "Sheetfile" "00_sheet/child.kicad_sch")
            (instances (project "Main" (path "/stale" (page "#")))
                       (project "Other" (path "/stale" (page "8")))))
          (lib_symbols (symbol "NewLib:Chip" (property "DATASHEET" "cached")))
          (symbol (uuid "part") (lib_id "NewLib:Chip") (at 16 23 90)
            (property "Datasheet" "" (at 10 10 0))
            (property "Revision" "A")
            (property "DATASHEET" "vendor.pdf" (at 24 53 90) (effects (hide yes))))
          (bus_alias "G" (members "A" "B")) (bus_alias "H" (members "C")))'''
        state = {'sheet_paths': {'instance': {'Main': [['/stale', '#', '/root', '3']]}},
                 'datasheets': ['part'], 'removed_aliases': {'G': ['A', 'B']}}
        doc = parse(apply_schematic_resave(text, state))
        sheet = doc.child('sheet')
        self.assertEqual(sheet.prop('Sheetfile').value(2), '00_sheet/child.kicad_sch')
        project_paths = {p.value(): (p.child('path').value(), p.child('path').child('page').value())
                         for p in sheet.child('instances').children('project')}
        self.assertEqual(project_paths, {'Main': ('/root', '3'), 'Other': ('/stale', '8')})
        self.assertEqual([a.value() for a in doc.children('bus_alias')], ['H'])
        self.assertEqual(doc.child('lib_symbols').child('symbol').prop('DATASHEET').value(2), 'cached')
        part = doc.child('symbol')
        self.assertEqual(part.child('lib_id').value(), 'NewLib:Chip')
        self.assertEqual(part.child('at').value(3), '90')
        self.assertEqual(part.prop('Revision').value(2), 'A')
        self.assertIsNone(part.prop('DATASHEET'))
        field = part.prop('Datasheet')
        self.assertEqual(field.value(2), 'vendor.pdf')
        self.assertEqual([v.value for v in field.child('at').items[1:]], ['24', '53', '90'])
        self.assertEqual(field.child('effects').child('hide').value(), 'yes')

    def test_rebuilt_object_must_still_match_the_verified_target(self):
        cases = [
            ('(sheet (uuid "wrong"))', {'sheet_paths': {'expected': {'P': []}}}),
            ('(sheet (uuid "s") (instances (project "P" (path "/old" (page "7")))))',
             {'sheet_paths': {'s': {'P': [['/old', '2', '/root', '3']]}}}),
            ('(symbol (uuid "s") (property "Datasheet" "one") (property "DATASHEET" "two"))',
             {'datasheets': ['s']}),
            ('(symbol (uuid "s")) (symbol (uuid "s"))', {'datasheets': ['s']}),
            ('(bus_alias "IO" (members "A"))', {'removed_aliases': {'IO': ['B']}}),
        ]
        for content, state in cases:
            with self.subTest(content=content), self.assertRaises(ValueError):
                apply_schematic_resave('(kicad_sch ' + content + ')', state)

    def test_omit_only_redundant_disabled_font_flag(self):
        state = {'omitted_disabled_fonts': True}
        text = '(kicad_sch (lib_symbols) (embedded_fonts no))'
        saved = apply_schematic_resave(text, state)
        self.assertIsNone(parse(saved).child('embedded_fonts'))
        self.assertEqual(apply_schematic_resave(saved, state), saved)
        for material in ('(embedded_files)', '(text (font (face "Custom")))', '(embedded_fonts yes)'):
            with self.subTest(material=material), self.assertRaises(ValueError):
                apply_schematic_resave(text[:-1] + material + ')', state)


if __name__ == '__main__':
    unittest.main()
