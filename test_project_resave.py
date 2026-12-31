import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from migrate_v1 import editor_change_history
from organize_project import digest, verify_output_hashes, write_json
from project_resave import replay_changes


class ProjectResaveTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        run = '_ad2kicad_work/run_1'
        self.live = self.root/'demo.kicad_pro'
        self.snapshot = self.root/run/'output'/self.live.name
        self.sheets = [['root', 'Demo'], ['b', 'Power']]
        self.original = {'schematic': {}, 'sheets': self.sheets, 'board': {'setting': 1}}
        write_json(self.snapshot, self.original)
        self.report = {'project_name': 'demo', 'run_directory': run,
                       'output_hashes': {self.live.name: digest(self.snapshot)}}

    def test_sheet_permutation_and_cache_survive_subsequent_rebuild(self):
        desired = {**self.original, 'sheets': self.sheets[::-1],
                   'schematic': {'used_designators': 'R,C'}}
        write_json(self.live, desired)
        changes = verify_output_hashes(self.root, self.report)
        history = self.root/'editor-resave.json'
        write_json(history, changes)
        previous = {'editor_resave_sha256': digest(history)}
        write_json(self.live, self.original)
        replay_changes(self.root, 'demo', editor_change_history(self.root, previous, []))
        self.assertEqual(json.loads(self.live.read_text(encoding='utf-8')), desired)
        write_json(history, [])
        with self.assertRaisesRegex(RuntimeError, 'missing or modified'):
            editor_change_history(self.root, previous, [])

    def test_reject_changed_settings_or_sheet_members(self):
        for edits in ({'board': {'setting': True}}, {'sheets': self.sheets[:1]},
                      {'sheets': [self.sheets[0]]*2}, {'schematic': {'bus_aliases': {}}}):
            with self.subTest(edits=edits):
                write_json(self.live, {**self.original, **edits})
                with self.assertRaisesRegex(RuntimeError, 'Managed file changed'):
                    verify_output_hashes(self.root, self.report)

    def test_tampered_output_cannot_authorize_an_editor_save(self):
        write_json(self.live, {**self.original, 'sheets': self.sheets[::-1]})
        write_json(self.snapshot, json.loads(self.live.read_text(encoding='utf-8')))
        with self.assertRaisesRegex(RuntimeError, 'snapshot missing or changed'):
            verify_output_hashes(self.root, self.report)


if __name__ == '__main__':
    unittest.main()
