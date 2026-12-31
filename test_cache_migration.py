"""Restore imported footprint dependencies and their models during rebuilds."""
import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from ad_source_libraries import external_library_hashes
from migrate_v1 import (preserve_model_manifest, require_models_preserved,
                       restore_import_cache)
from model_assets import ModelCollector
import organize_project
import migrate_v1
from organize_project import digest
from project_artifacts import artifact_path
from schematic_footprints import _trusted_caches
from sexpr import parse


class CacheMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory(prefix='ad2kicad-cache-migrate-')
        self.addCleanup(self.temporary.cleanup)
        self.root=Path(self.temporary.name)
        self.original=self.root/'verified-input'
        self.candidate=self.root/'candidate'
        self.original.mkdir();self.candidate.mkdir()
        self.snapshot=self.original/'import-cache'/'C0603.kicad_mod'
        self.snapshot.parent.mkdir()
        self.snapshot.write_text('(footprint "C0603")\n',encoding='utf-8')
        self.cache={
            'source_name':'C0603',
            'source_relative':'Mother_Board-import-fps.pretty/C0603.kicad_mod',
            'input_relative':'import-cache/C0603.kicad_mod',
            'source_sha256':digest(self.snapshot),
            'uuid':'import-cache:Mother_Board-import-fps.pretty/C0603.kicad_mod',
            'model_references':[],
        }

    def test_restore_uses_verified_snapshot_without_original_live_cache(self):
        self.assertEqual(restore_import_cache(self.original,self.candidate,{
            'schematic_cache_footprints':[self.cache]}),1)
        self.assertEqual((self.candidate/self.cache['source_relative']).read_bytes(),
                         self.snapshot.read_bytes())

    def test_missing_snapshot_is_rejected(self):
        self.snapshot.unlink()
        with self.assertRaisesRegex(RuntimeError,'snapshot missing or changed'):
            restore_import_cache(self.original,self.candidate,{
                'schematic_cache_footprints':[self.cache]})

    def test_changed_snapshot_is_rejected(self):
        self.snapshot.write_text('(footprint "different")\n',encoding='utf-8')
        with self.assertRaisesRegex(RuntimeError,'snapshot missing or changed'):
            restore_import_cache(self.original,self.candidate,{
                'schematic_cache_footprints':[self.cache]})

    def test_cache_paths_cannot_escape_either_root(self):
        for key in ('source_relative','input_relative'):
            with self.subTest(key=key):
                unsafe=dict(self.cache,**{key:'../escape.kicad_mod'})
                with self.assertRaisesRegex(RuntimeError,'Unsafe recorded import cache path'):
                    restore_import_cache(self.original,self.candidate,{
                        'schematic_cache_footprints':[unsafe]})

    def test_absolute_import_cache_relocates_without_live_original_directory(self):
        old_project=self.root/'removed-project'
        old_cache=old_project/Path(self.cache['source_relative']).parent
        cache=dict(self.cache,source_file=str(old_cache/'C0603.kicad_mod'))
        text=('(fp_lib_table (version 7)\n'
              '  (lib (name "cache") (type "KiCad") (uri '+json.dumps(str(old_cache))+')'
              ' (options "other=1|kicad_import_cache=1") (descr "original cache"))\n'
              '  (lib (name "normal") (type "KiCad") (uri '+json.dumps(str(old_cache))+') (options ""))\n'
              '  (lib (name "other") (type "Legacy") (uri '+json.dumps(str(old_cache))+')'
              ' (options "kicad_import_cache=1"))\n)\n')
        (self.original/'fp-lib-table').write_text(text,encoding='utf-8')
        (self.candidate/'fp-lib-table').write_text(text,encoding='utf-8')
        before=(self.original/'fp-lib-table').read_bytes()
        snapshot_bytes=self.snapshot.read_bytes()
        self.assertFalse(old_cache.exists())
        self.assertEqual(restore_import_cache(self.original,self.candidate,{
            'schematic_cache_footprints':[cache]}),1)
        expected=self.candidate/Path(self.cache['source_relative']).parent
        self.assertEqual(_trusted_caches(self.candidate,self.candidate),[expected])
        libraries=parse((self.candidate/'fp-lib-table').read_text(encoding='utf-8')).children('lib')
        self.assertEqual([library.child('uri').value() for library in libraries],[
            '${KIPRJMOD}/Mother_Board-import-fps.pretty',str(old_cache),str(old_cache)])
        self.assertEqual((self.original/'fp-lib-table').read_bytes(),before)
        self.assertEqual(self.snapshot.read_bytes(),snapshot_bytes)

    def test_conflicting_absolute_cache_relocations_are_rejected(self):
        old_source=self.root/'removed-project'/'cache.pretty'/'C0603.kicad_mod'
        first=dict(self.cache,source_file=str(old_source))
        second=dict(first,source_relative='different.pretty/C0603.kicad_mod')
        with self.assertRaisesRegex(RuntimeError,'Conflicting import cache URI relocation'):
            restore_import_cache(self.original,self.candidate,{
                'schematic_cache_footprints':[first,second]})

    def test_registered_altium_library_is_restored_once_for_multiple_members(self):
        snapshot=self.original/'SMU.PcbLib'
        snapshot.write_bytes(b'project Altium library')
        old_library=self.root/'old-project'/'SMU.PcbLib'
        table=self.candidate/'fp-lib-table'
        table.write_text('(fp_lib_table (lib (name "SMU") (type "Altium Designer") '
                         '(uri '+json.dumps(str(old_library))+') (options "")))',encoding='utf-8')
        library={'source_kind':'altium_pcblib','source_file':str(old_library),
                 'source_relative':'SMU.PcbLib','input_relative':snapshot.name,
                 'source_sha256':digest(snapshot)}
        rows=[dict(library,source_name=name) for name in ('XH_2.5-2P','SMD-6.6*6.6')]
        self.assertEqual(restore_import_cache(self.original,self.candidate,{
            'schematic_cache_footprints':rows}),1)
        self.assertEqual((self.candidate/'SMU.PcbLib').read_bytes(),snapshot.read_bytes())
        self.assertEqual(parse(table.read_text('utf-8')).child('lib').child('uri').value(),
                         '${KIPRJMOD}/SMU.PcbLib')

    def test_legacy_mapping_without_cache_remains_supported(self):
        self.assertEqual(restore_import_cache(self.original,self.candidate,{'footprints':[]}),0)
        self.assertEqual(preserve_model_manifest(self.root,{}, {'footprints':[]},
                                                self.root/'unused.json'),[])
        require_models_preserved({'footprints':[]},{'footprints':[]})

    def test_cache_external_model_survives_after_original_source_is_removed(self):
        project=self.root/'project';project.mkdir()
        board=project/'Main.kicad_pcb'
        board.write_text('(kicad_pcb)\n',encoding='utf-8')
        original_model=self.root/'old-model.step'
        model_bytes=b'ISO-10303-21;\nEND-ISO-10303-21;\n'
        original_model.write_bytes(model_bytes)
        asset=project/'01_Lib'/'Old.3dmodels'/'case.step'
        asset.parent.mkdir(parents=True);asset.write_bytes(model_bytes)
        model={'index':0,'original':str(original_model),'status':'collected',
               'sha256':digest(asset),'asset_path':asset.relative_to(project).as_posix()}
        old_cache=dict(self.cache,model_references=[model])
        old_mapping={'footprints':[],'schematic_cache_footprints':[old_cache]}
        manifest=self.root/'preserved-models.json'
        entries=preserve_model_manifest(project,{
            'output_hashes':{model['asset_path']:model['sha256']}},old_mapping,manifest)
        self.assertEqual(len(entries),1)
        self.assertEqual(json.loads(manifest.read_text(encoding='utf-8'))['entries'][0]['uuid'],
                         self.cache['uuid'])
        original_model.unlink()
        collector=ModelCollector(board,self.candidate/'01_Lib','New',
                                 project_root=self.candidate,preserved_models=manifest)
        rebuilt=collector.collect(self.cache['uuid'],0,model['original'])
        self.assertEqual(rebuilt['status'],'collected')
        self.assertEqual(rebuilt['sha256'],model['sha256'])
        self.assertEqual((self.candidate/rebuilt['asset_path']).read_bytes(),model_bytes)
        new_mapping={'footprints':[],'footprint_library_sources':[
            dict(self.cache,model_references=[rebuilt])]}
        require_models_preserved(old_mapping,new_mapping)
        with self.assertRaisesRegex(RuntimeError,'loses or changes'):
            require_models_preserved(old_mapping,{'footprints':[],'schematic_cache_footprints':[]})

    def test_changed_collected_cache_model_is_rejected(self):
        asset=self.root/'01_Lib'/'Old.3dmodels'/'case.step'
        asset.parent.mkdir(parents=True);asset.write_bytes(b'verified model')
        model={'index':0,'original':'missing.step','status':'collected',
               'sha256':digest(asset),'asset_path':asset.relative_to(self.root).as_posix()}
        previous={'output_hashes':{model['asset_path']:model['sha256']}}
        asset.write_bytes(b'changed model')
        with self.assertRaisesRegex(RuntimeError,'not hash-verified'):
            preserve_model_manifest(self.root,previous,{
                'schematic_cache_footprints':[dict(self.cache,model_references=[model])]},
                self.root/'preserved-models.json')

    def test_replacing_cache_with_ad_library_keeps_model_for_every_old_placement(self):
        model = {'index': 0, 'original': 'old.step', 'status': 'collected', 'sha256': 'fixed model hash'}
        old = dict(self.cache, source_kind='project_import_cache', model_references=[model],
                   instances=[{'uuid': 'a'}, {'uuid': 'b'}])
        before = {'schematic_cache_footprints': [old]}
        selected = dict(old, uuid='altium-pcblib:parts:C0603', source_kind='altium_pcblib',
                        model_references=[dict(model, original='new.step')], instances=[{'uuid': 'a'}])
        after = {'footprint_library_sources': [selected]}
        with self.assertRaisesRegex(RuntimeError, 'loses or changes'):
            require_models_preserved(before, after)
        selected['instances'].append({'uuid': 'b'})
        require_models_preserved(before, after)
        selected['model_references'][0]['sha256'] = 'different model hash'
        with self.assertRaisesRegex(RuntimeError, 'loses or changes'):
            require_models_preserved(before, after)

    def test_registered_cache_adds_unmapped_members_and_keeps_verified_snapshot(self):
        project = self.root/'project'
        library = project/'cache.pretty'
        library.mkdir(parents=True)
        (library/'Existing.kicad_mod').write_bytes(b'live version')
        (library/'C0603.kicad_mod').write_bytes(b'additional member')
        (self.candidate/'cache.pretty').mkdir()
        existing = self.candidate/'cache.pretty'/'Existing.kicad_mod'
        existing.write_bytes(b'verified version')
        (self.candidate/'fp-lib-table').write_text(
            '(fp_lib_table (lib (type "KiCad") (uri ' + json.dumps(str(library)) + ') '
            '(options "kicad_import_cache=1")))', encoding='utf-8')
        migrate_v1.supplement_registered_caches(project, self.candidate)
        self.assertEqual(existing.read_bytes(), b'verified version')
        self.assertEqual((existing.parent/'C0603.kicad_mod').read_bytes(), b'additional member')
        self.assertEqual(_trusted_caches(self.candidate, self.candidate), [existing.parent])

    def test_source_snapshot_passes_through_and_tampering_is_rejected(self):
        saved = self.original/'ad_source_libraries'
        saved.mkdir()
        index = saved/'index.json'
        index.write_text('{"libraries": []}', encoding='utf-8')
        previous = {'library_canonicalization_version': 1, 'source_library_index_sha256': digest(index)}
        self.assertEqual(migrate_v1.source_library_arguments(self.root, self.original, previous,
                         self.candidate, self.candidate),
                         ['--preserved-source-libraries', str(saved), '--source-library-dir', str(self.candidate)])
        index.write_bytes(b'changed')
        with self.assertRaisesRegex(RuntimeError, 'missing or changed'):
            migrate_v1.source_library_arguments(self.root, self.original, previous, None, self.candidate)

    def test_old_projects_restore_unarchived_nested_libraries_and_registered_aliases(self):
        project = self.root/'old'
        library = project/'custom source'/'Part.SchLib'
        library.parent.mkdir(parents=True)
        library.write_bytes(b'source library')
        (self.original/'sym-lib-table').write_text(
            '(sym_lib_table (lib (name "MyAlias") (type "Altium Designer") '
            '(uri "${KIPRJMOD}/custom source/Part.SchLib")))', encoding='utf-8')
        args = migrate_v1.source_library_arguments(project, self.original, {}, None, self.candidate)
        rows = json.loads((Path(args[1])/'index.json').read_text(encoding='utf-8'))['libraries']
        self.assertEqual(args[0], '--preserved-source-libraries')
        self.assertEqual(rows[0]['aliases'], ['MyAlias', 'Part'])
        self.assertEqual((Path(args[1])/rows[0]['path']).read_bytes(), library.read_bytes())


class SymbolNamingUpgradeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ad2kicad-symbol-upgrade-')
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name)
        self.marker = artifact_path(self.project, 'AD2KICAD_REPORT.json')
        self.marker.parent.mkdir()
        self.report = {'schema_version': 2, 'library_name': 'ExistingLib', 'output_hashes': {}}

    def run_entry(self, *options):
        self.marker.write_text(json.dumps(self.report), encoding='utf-8')
        before = self.marker.read_bytes()
        args = ['organize_project.py', '--project', str(self.project), '--kicad-cli', 'cli', *options]
        output = StringIO()
        with patch('sys.argv', args), patch.object(organize_project, 'NICK'), \
                patch.object(organize_project, 'validate_layout'), \
                patch.object(organize_project, 'repair_generated_sheetfiles', return_value=[]), \
                patch('migrate_v1.migrate', return_value={'status': 'upgraded'}) as rebuild, \
                redirect_stdout(output):
            organize_project.main()
        self.assertEqual(self.marker.read_bytes(), before)
        return json.loads(output.getvalue()), rebuild

    def test_normal_entry_upgrades_only_older_projects(self):
        result, rebuild = self.run_entry()
        rebuild.assert_called_once_with(self.project.resolve(), Path('cli').resolve(), 'ExistingLib', source_library_dir=None)
        self.assertEqual(result['status'], 'upgraded')
        self.report['symbol_naming_version'] = 1
        result, rebuild = self.run_entry()
        self.assertTrue(rebuild.called)
        self.report['library_canonicalization_version'] = 1
        result, rebuild = self.run_entry()
        rebuild.assert_not_called()
        self.assertEqual(result['status'], 'already_configured_verified')

    def test_verify_only_checks_legacy_project_without_upgrading(self):
        result, rebuild = self.run_entry('--verify-only')
        rebuild.assert_not_called()
        self.assertEqual(result['status'], 'already_configured_verified')
        self.assertTrue(result['symbol_name_upgrade_available'])
        self.assertTrue(result['library_upgrade_available'])

    def test_explicit_source_selection_can_be_reused_changed_or_replaced(self):
        self.report.update(symbol_naming_version=1, library_canonicalization_version=1)
        directory = self.project/'AD Libraries'
        directory.mkdir()
        sample = directory/'Parts.SchLib'
        sample.write_bytes(b'first revision')
        _, rebuild = self.run_entry('--source-library-dir', str(directory))
        self.assertEqual(rebuild.call_args.kwargs['source_library_dir'], directory)
        self.report.update(source_library_dir=str(directory), external_library_hashes=external_library_hashes(directory))
        result, rebuild = self.run_entry('--source-library-dir', str(directory))
        rebuild.assert_not_called()
        self.assertFalse(result['library_upgrade_available'])
        sample.write_bytes(b'new revision')
        _, rebuild = self.run_entry('--source-library-dir', str(directory))
        self.assertTrue(rebuild.called)
        sample.unlink()
        directory.rmdir()
        result, rebuild = self.run_entry()
        rebuild.assert_not_called()
        self.assertEqual(result['status'], 'already_configured_verified')

    def test_name_upgrade_keeps_original_ad_backup_tree(self):
        active = self.project/'active'
        candidate = self.project/'candidate'
        before = self.project/'before'
        backup = Path('01_Lib', 'AD_lib_bak')
        symbol = Path('01_Lib', 'ExistingLib.kicad_sym')
        for root in (active, candidate):
            (root/'00_sheet').mkdir(parents=True)
            (root/backup).mkdir(parents=True)
        (active/symbol).write_bytes(b'old names')
        (candidate/symbol).write_bytes(b'new names')
        (active/backup/'fp-lib-table').write_bytes(b'original user copy')
        (candidate/backup/'fp-lib-table').write_bytes(b'rebuilt table')
        (candidate/backup/'candidate-only').write_bytes(b'generated')
        (active/backup/'custom').mkdir()
        (active/backup/'custom'/'part.SchLib').write_bytes(b'added by user')
        shutil.copytree(active, before)

        migrate_v1.sync_project_directories(candidate, active, before, keep_ad_backup=True)

        self.assertEqual((active/symbol).read_bytes(), b'new names')
        self.assertEqual((active/backup/'fp-lib-table').read_bytes(), b'original user copy')
        self.assertEqual((active/backup/'custom'/'part.SchLib').read_bytes(), b'added by user')
        self.assertFalse((active/backup/'candidate-only').exists())


if __name__=='__main__':
    unittest.main()
