import unittest

from editor_resave import schematic_resave, symbol_cache_signature
from sexpr import parse


ROOT = 'aaaa0001-0000-0000-0000-000000000001'
STALE = 'bbbb0001-0000-0000-0000-000000000001'
SHEET = 'cccc0001-0000-0000-0000-000000000001'
PART = 'dddd0001-0000-0000-0000-000000000001'
FIELDS = '(property "Datasheet" "" (at 1 2 0)) (property "DATASHEET" "manual.pdf" (at 3 4 0))'
FOLDED = '(property "Datasheet" "manual.pdf" (at 3 4 0))'
ALIAS = '(bus_alias "Pair" (members "D+" "D-"))'


def sheet(root, page, name='demo', identity=SHEET):
    return f'(sheet (uuid {identity}) (instances (project "{name}" (path "/{root}" (page "{page}")))))'


def schematic(*parts):
    return f'(kicad_sch (uuid {ROOT}) ' + '\n'.join(parts) + ')'


def classify(old, new, **options):
    settings = dict(project_name='demo', root_uuids={'demo.kicad_sch': ROOT},
                    bus_aliases={'Pair': ['D+', 'D-']})
    return schematic_resave(old, new, **{**settings, **options})


class EditorSaveTests(unittest.TestCase):
    def test_cli_omits_only_disabled_fonts_on_an_empty_cache_top_level_sheet(self):
        new = schematic('(lib_symbols)', '(text "A" (effects (font (size 1 1))))')
        old = new[:-1] + '(embedded_fonts no))'
        self.assertTrue(classify(old, new)['omitted_disabled_fonts'])
        self.assertNotIn('omitted_disabled_fonts', classify(old, old))
        self.assertIsNone(classify(new, old))
        self.assertIsNone(classify(old, new, root_uuids={}))
        self.assertIsNone(classify(old.replace('fonts no', 'fonts yes'), new))
        self.assertIsNone(classify(old, new.replace('text "A"', 'text "B"')))
        self.assertIsNone(classify(old[:-1] + '(embedded_fonts no))', new))
        self.assertIsNone(classify(old.replace('lib_symbols', 'lib_symbols (symbol "Lib:Part")'),
                                   new.replace('lib_symbols', 'lib_symbols (symbol "Lib:Part")')))
        for token in ('(embedded_files (file (name "x.ttf")))', '(effects (font (face "Custom")))'):
            self.assertIsNone(classify(old[:-1] + token + ')', new[:-1] + token + ')'))
        self.assertIsNone(classify(old[:-1] + ALIAS + ')', new))

    def test_replay_state_with_placeholder_page_and_coalesced_datasheet(self):
        old = schematic(sheet(STALE, '#'), f'(symbol (uuid {PART}) {FIELDS})', ALIAS)
        new = schematic(sheet(ROOT, '2'), f'(symbol (uuid {PART}) {FOLDED})')
        self.assertEqual(classify(old, new), {
            'sheet_paths': {SHEET: {'demo': [['/' + STALE, '#', '/' + ROOT, '2']]}},
            'datasheets': [PART], 'removed_aliases': {'Pair': ['D+', 'D-']}})

    def test_reject_unproven_alias_and_changed_datasheet(self):
        self.assertIsNone(classify(schematic(ALIAS), schematic(), bus_aliases={'Pair': ['D-', 'D+']}))
        self.assertIsNone(classify(schematic(ALIAS, ALIAS), schematic()))
        self.assertIsNone(classify(schematic(ALIAS), schematic(), root_uuids=[]))
        def symbol(fields):
            return schematic(f'(symbol (uuid {PART}) {fields})')
        for old, new in [
            (FIELDS.replace('""', '"other.pdf"'), FOLDED),
            (FIELDS, FOLDED.replace('manual.pdf', 'changed.pdf')),
            (FIELDS, FOLDED.replace('3 4', '1 2')),
            (FIELDS + ' (property "datasheet" "")', FOLDED),
        ]:
            with self.subTest(old=old, new=new):
                self.assertIsNone(classify(symbol(old), symbol(new)))

    def test_reject_unproven_path_or_page_changes(self):
        old = schematic(sheet(STALE, '4'))
        for updated in (sheet(PART, '4'), sheet(ROOT, '#'), sheet(ROOT, '2A'),
                        sheet(ROOT, '5', name='other'), sheet(ROOT, '4', identity=PART),
                        sheet(ROOT + '/' + SHEET, '2')):
            with self.subTest(updated=updated):
                self.assertIsNone(classify(old, schematic(updated)))
        self.assertIsNone(classify(old, schematic(sheet(ROOT, '2')), root_uuids=[ROOT, STALE]))
        self.assertIsNone(classify(schematic(sheet(ROOT, '4')), schematic(sheet(ROOT, '2'))))
        self.assertIsNone(classify(schematic(sheet(STALE, '4'), sheet(STALE, '5')),
                                   schematic(sheet(ROOT, '2'), sheet(ROOT, '3'))))
        root_page = '(sheet_instances (path "/" (page "1")))'
        self.assertIsNone(classify(schematic(sheet(STALE, '#'), root_page),
                                   schematic(sheet(ROOT, '1'), root_page)))

    def test_reject_hidden_design_changes_and_ordered_or_quoted_data(self):
        old = schematic(sheet(STALE, '#'), '(wire (pts (xy 1 2) (xy 3 4)))', '(label "node A")')
        valid = old.replace(STALE, ROOT).replace('"#"', '"2"')
        self.assertIsNotNone(classify(old, valid.replace('(xy', '\n\t(xy')))
        for edited in (valid.replace('1 2', '2 1'),
                       valid.replace('(xy 1 2) (xy 3 4)', '(xy 3 4) (xy 1 2)'),
                       valid.replace('node A', 'node  A'),
                       valid.replace('"node A"', 'node A'), valid[:-1]):
            with self.subTest(edited=edited):
                self.assertIsNone(classify(old, edited))


class SymbolCacheTests(unittest.TestCase):
    arc1 = '(arc (start 0 1) (mid 1 2) (end 2 3) (fill (type none)))'
    arc2 = '(arc (start 2 1) (mid 3 2) (end 4 3) (fill (type none)))'
    line1 = '(polyline (pts (xy 1 2) (xy 3 4)) (fill (type none)))'
    line2 = '(polyline (pts (xy 3 4) (xy 5 6)) (fill (type none)))'

    def definition(self, graphics, name='Part', prop='(property "Value" "a b")'):
        return f'(symbol "{name}" {prop} (symbol "Part_1_1" {graphics}))'

    def signature(self, definition):
        return symbol_cache_signature(parse(definition), 'Part')

    def test_only_unfilled_arcs_move_in_graphics_run(self):
        old = self.definition(' '.join([self.line1, self.arc1, self.line2, self.arc2]))
        new = self.definition(' '.join([self.arc2, self.line1, self.arc1, self.line2]), 'Lib:Part')
        self.assertEqual(self.signature(old), self.signature(new))
        old_doc = schematic(f'(lib_symbols {old})')
        self.assertIsNotNone(classify(old_doc, schematic(f'(lib_symbols {new.replace("Lib:", "")})')))
        self.assertIsNone(classify(old_doc, schematic(f'(lib_symbols {new})')))

    def test_reject_content_order_and_multiplicity_changes(self):
        ordered = self.definition(' '.join([self.line1, self.line2, self.arc1, self.arc2]))
        for altered in [ordered.replace('mid 1 2', 'mid 2 1'),
                        ordered.replace(self.arc2, self.arc1),
                        ordered.replace(f'{self.line1} {self.line2}', f'{self.line2} {self.line1}'),
                        ordered.replace('xy 3 4', 'xy 4 3'), ordered.replace('a b', 'a  b')]:
            with self.subTest(altered=altered):
                self.assertNotEqual(self.signature(ordered), self.signature(altered))
        for barrier in ('(pin passive line)', self.arc1.replace('type none', 'type background')):
            a = self.definition(' '.join([self.arc1, barrier, self.arc2]))
            b = self.definition(' '.join([self.arc2, barrier, self.arc1]))
            self.assertNotEqual(self.signature(a), self.signature(b))
        p1, p2 = '(property "Value" "V")', '(property "Footprint" "FP")'
        self.assertNotEqual(self.signature(self.definition('', prop=p1 + p2)),
                            self.signature(self.definition('', prop=p2 + p1)))


if __name__ == '__main__':
    unittest.main()
