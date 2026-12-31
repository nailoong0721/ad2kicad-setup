"""Upgrade a verified v1 project to root schematic + readable footprint names.

Rebuild from the hash-verified original snapshot in an isolated candidate, then
preserve v1 as a full backup and publish only the validated managed files.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from ad_source_libraries import external_library_hashes, snapshot_source_libraries
from organize_project import check_nickname,digest,report_nickname,safe_tree,validate_layout,verify_output_hashes,write_json
from project_artifacts import ARTIFACT_NAMES,artifact_path,find_artifact,relocate_legacy_artifacts
from schematic_footprints import _trusted_caches
from sexpr import edits,parse,replace_atom


def asset_inventory(project, root_names):
    result={}
    for name in ('00_sheet','01_Lib'):
        directory=project/name
        safe_tree(directory)
        if not directory.is_dir(): raise RuntimeError('Missing asset directory: '+str(directory))
        result[name]='DIRECTORY'
        for path in directory.rglob('*'):
            result[path.relative_to(project).as_posix()]=digest(path) if path.is_file() else 'DIRECTORY'
    for name in root_names:
        path=project/name
        safe_tree(path)
        if path.exists() and not path.is_file(): raise RuntimeError('Managed root asset is not a file: '+str(path))
        result[name]=digest(path) if path.is_file() else None
    return result


def preserve_managed(source, destination, root_names):
    """Copy every managed byte, including old libraries absent from v1 hashes."""
    expected=asset_inventory(source,root_names)
    destination.mkdir()
    for name in ('00_sheet','01_Lib'):
        shutil.copytree(source/name,destination/name)
    for name in root_names:
        if (source/name).is_file():
            (destination/name).parent.mkdir(parents=True,exist_ok=True)
            shutil.copy2(source/name,destination/name)
    if asset_inventory(destination,root_names)!=expected:
        raise RuntimeError('Full asset backup verification failed: '+str(destination))
    if asset_inventory(source,root_names)!=expected:
        raise RuntimeError('Assets changed while copying backup: '+str(source))
    return expected


def require_preserved(current, preserved):
    """Never replace/delete an existing file before its exact bytes are saved."""
    safe_tree(current);safe_tree(preserved)
    if not current.is_file() or not preserved.is_file() or digest(current)!=digest(preserved):
        raise RuntimeError('Asset changed or lacks a verified backup: '+str(current))


def sync_directory(source, destination, preserved):
    """Synchronize children without renaming/removing the destination directory.

    Existing directories retain their identity, so Explorer/editor directory
    handles without FILE_SHARE_DELETE do not prevent publishing. File removals
    require a verified copy; extra directories use empty-only rmdir.
    """
    safe_tree(source);safe_tree(destination);safe_tree(preserved)
    if not source.is_dir() or not destination.is_dir() or not preserved.is_dir():
        raise RuntimeError('Directory synchronization requires three existing directories')
    wanted={p.relative_to(source):p for p in source.rglob('*')}
    # Create directories first, including intentionally empty model libraries.
    for relative,path in sorted(wanted.items(),key=lambda item:len(item[0].parts)):
        if path.is_dir():
            target=destination/relative
            if target.exists() and not target.is_dir():
                raise RuntimeError('File/directory type collision: '+str(target))
            target.mkdir(exist_ok=True)
    for relative,path in wanted.items():
        if not path.is_file(): continue
        target=destination/relative
        safe_tree(target)
        if target.exists():
            if not target.is_file(): raise RuntimeError('File/directory type collision: '+str(target))
            if digest(target)==digest(path): continue
            require_preserved(target,preserved/relative)
        shutil.copy2(path,target)
        if digest(target)!=digest(path): raise RuntimeError('Synchronized file hash mismatch: '+str(target))
    # Remove obsolete files only after all replacements have been copied.
    for target in destination.rglob('*'):
        relative=target.relative_to(destination)
        if target.is_file() and relative not in wanted:
            require_preserved(target,preserved/relative)
            target.unlink()
    extra_dirs=[p for p in destination.rglob('*') if p.is_dir() and p.relative_to(destination) not in wanted]
    for directory in sorted(extra_dirs,key=lambda path:len(path.parts),reverse=True):
        safe_tree(directory)
        directory.rmdir()


def sync_root_file(source, destination, preserved):
    safe_tree(source);safe_tree(destination)
    if source.is_file():
        if destination.exists():
            if not destination.is_file(): raise RuntimeError('Managed root asset is not a file: '+str(destination))
            if digest(source)==digest(destination): return
            require_preserved(destination,preserved)
        destination.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(source,destination)
        if digest(source)!=digest(destination): raise RuntimeError('Root asset hash mismatch: '+str(destination))
    elif destination.exists():
        require_preserved(destination,preserved)
        destination.unlink()


def sync_project_directories(source, destination, preserved, keep_ad_backup):
    sync_directory(source/'00_sheet', destination/'00_sheet', preserved/'00_sheet')
    source_lib, target_lib, saved_lib = (root/'01_Lib' for root in (source, destination, preserved))
    if not keep_ad_backup:
        sync_directory(source_lib, target_lib, saved_lib)
        return
    # Both validated libraries have the same nickname and required children.
    # The original AD archive can also contain untracked user files.
    for child in source_lib.iterdir():
        if child.name == 'AD_lib_bak':
            continue
        sync = sync_directory if child.is_dir() else sync_root_file
        sync(child, target_lib/child.name, saved_lib/child.name)


def model_footprints(mapping):
    for group in ('footprints', 'schematic_cache_footprints', 'footprint_library_sources'):
        yield from mapping.get(group, [])


def preserve_model_manifest(project, previous, mapping, destination):
    """Rebuild external models from verified project assets, not obsolete paths."""
    entries=[]
    for footprint in model_footprints(mapping):
        for model in footprint.get('model_references',[]):
            if model.get('status')!='collected' or model['original'].startswith('kicad-embed://'): continue
            relative=model['asset_path']
            expected=previous['output_hashes'].get(relative)
            path=project/relative
            if not expected or expected!=model['sha256'] or digest(path)!=expected:
                raise RuntimeError('Previously collected model is not hash-verified: '+relative)
            entries.append({'uuid':footprint['uuid'],'index':model['index'],'original':model['original'],
                            'path':str(path.resolve()),'sha256':expected})
    if entries: write_json(destination,{'schema_version':1,'entries':entries})
    return entries


def require_models_preserved(before, after):
    """Never publish a rebuild that loses or changes an already collected model."""
    rebuilt={(fp['uuid'],model['index'],model['original']):model
             for fp in model_footprints(after)
             for model in fp.get('model_references',[])}
    for fp in model_footprints(before):
        for model in fp.get('model_references',[]):
            if model.get('status')!='collected': continue
            key=(fp['uuid'],model['index'],model['original'])
            new=rebuilt.get(key,{})
            if new.get('status')=='collected' and new.get('sha256')==model['sha256']:
                continue
            if fp.get('source_kind') in {'altium_pcblib', 'project_import_cache'}:
                # Switching from an import cache to an AD library changes the
                # source UUID and may change a model URI. Verify that every
                # affected placement still references the exact model bytes.
                def placements(row):
                    return set(row.get('board_uuids', [])) | {instance['uuid'] for instance in row.get('instances', [])}

                expected_placements = placements(fp)
                preserved = set()
                for row in after.get('footprint_library_sources', []) + after.get('schematic_cache_footprints', []):
                    if row.get('source_name') != fp.get('source_name'):
                        continue
                    if any(m.get('status') == 'collected' and m.get('sha256') == model['sha256']
                           and m.get('index') == model['index'] for m in row.get('model_references', [])):
                        preserved.update(placements(row))
                if expected_placements and expected_placements <= preserved:
                    continue
            raise RuntimeError('Candidate loses or changes a previously collected model: '+repr(key))


def restore_import_cache(original, candidate, mapping):
    """Restore the verified source libraries used by the previous conversion."""
    original=Path(original).resolve();candidate=Path(candidate).resolve()
    restored={};relocations={}
    for row in mapping.get('schematic_cache_footprints',[]) + mapping.get('footprint_library_sources',[]):
        is_altium=row.get('source_kind')=='altium_pcblib'
        if is_altium and Path(row.get('input_relative', '')).parts[:1] == ('ad_source_libraries',):
            # The complete source-library snapshot is passed to the candidate.
            # A new selection can replace previously used external libraries.
            continue
        extension='.pcblib' if is_altium else '.kicad_mod'
        relatives=[]
        for key in ('source_relative','input_relative'):
            value=row.get(key,'')
            if not isinstance(value,str) or not value:
                raise RuntimeError('Unsafe recorded import cache path: '+repr(value))
            relative=Path(value)
            if (relative.is_absolute() or relative.drive or '..' in relative.parts
                    or relative.suffix.lower()!=extension):
                raise RuntimeError('Unsafe recorded import cache path: '+repr(value))
            relatives.append(relative)
        source=original/relatives[1];target=candidate/relatives[0]
        safe_tree(source);safe_tree(target)
        source.resolve().relative_to(original);target.resolve().relative_to(candidate)
        expected=row.get('source_sha256')
        if not source.is_file() or digest(source)!=expected:
            raise RuntimeError('Original import cache snapshot missing or changed: '+str(source))
        # Absolute project-local importer URIs otherwise keep pointing at the
        # previous project. Only recorded sources can authorize relocation;
        # old synthetic mappings without source_file need no table rewrite.
        recorded=row.get('source_file')
        if recorded:
            recorded=Path(recorded)
            if (not recorded.is_absolute() or recorded.name.casefold()!=relatives[0].name.casefold()
                    or '..' in recorded.parts):
                raise RuntimeError('Unsafe recorded import cache source: '+str(recorded))
            library_path=recorded if is_altium else recorded.parent
            relative_library=relatives[0] if is_altium else relatives[0].parent
            old_uri=('Altium Designer' if is_altium else 'KiCad',os.path.normcase(os.path.abspath(library_path)))
            new_uri='${KIPRJMOD}/'+relative_library.as_posix()
            if old_uri in relocations and relocations[old_uri]!=new_uri:
                raise RuntimeError('Conflicting import cache URI relocation: '+str(library_path))
            relocations[old_uri]=new_uri
        identity=relatives[0].as_posix().casefold()
        if identity in restored:
            if restored[identity]!=expected:
                raise RuntimeError('Conflicting import cache snapshot: '+str(relatives[0]))
            continue
        if target.exists() and (not target.is_file() or digest(target)!=expected):
            raise RuntimeError('Import cache restore would overwrite a different input: '+str(target))
        target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(source,target)
        if digest(target)!=expected:
            raise RuntimeError('Restored import cache hash mismatch: '+str(target))
        restored[identity]=expected
    table=candidate/'fp-lib-table'
    if relocations and table.is_file():
        safe_tree(table)
        text=table.read_text(encoding='utf-8');replacements=[]
        for library in parse(text).children('lib'):
            kind,options,uri=(library.child(key) for key in ('type','options','uri'))
            if kind is None or uri is None:
                continue
            is_cache=(kind.value()=='KiCad' and options is not None and
                      'kicad_import_cache=1' in {part.strip() for part in re.split(r'[|;]',options.value())})
            if not is_cache and kind.value()!='Altium Designer':
                continue
            value=uri.value().replace('\\','/')
            if re.search(r'\$\{|\$\(|%[^%]+%|://',value) or value.startswith('//'):
                continue
            path=Path(value)
            if not path.is_absolute(): continue
            new_uri=relocations.get((kind.value(),os.path.normcase(os.path.abspath(path))))
            if new_uri is not None:
                replacements.append(replace_atom(uri.items[1],new_uri))
        if replacements:
            table.write_text(edits(text,replacements),encoding='utf-8')
    return len(restored)


def supplement_registered_caches(project, candidate):
    """Use surviving import caches to supplement older per-footprint snapshots."""
    libraries = set(_trusted_caches(candidate, project))
    for library in sorted(libraries):
        target_dir = candidate / library.relative_to(project)
        target_dir.mkdir(parents=True, exist_ok=True)
        for source in library.glob('*.kicad_mod'):
            target = target_dir / source.name
            if not target.exists() and source.is_file():
                safe_tree(source)
                shutil.copy2(source, target)
                if digest(target) != digest(source):
                    raise RuntimeError('Import cache changed while copying: ' + str(source))
    if libraries:
        # Absolute local entries may have had no previously used cache members,
        # so restore_import_cache had no recorded source URI to relocate.
        table = candidate / 'fp-lib-table'
        text = table.read_text(encoding='utf-8')
        replacements = []
        for item in parse(text).children('lib'):
            kind, uri, options = (item.child(key) for key in ('type', 'uri', 'options'))
            if not kind or kind.value() != 'KiCad' or not uri or not options:
                continue
            flags = {flag.strip() for flag in re.split(r'[|;]', options.value())}
            library = Path(uri.value())
            if 'kicad_import_cache=1' in flags and library.is_absolute() and library in libraries:
                relative = library.relative_to(project).as_posix()
                replacements.append(replace_atom(uri.items[1], '${KIPRJMOD}/' + relative))
        if replacements:
            table.write_text(edits(text, replacements), encoding='utf-8')


def library_rebuild_needed(report, source_library_dir=None):
    if report.get('library_canonicalization_version', 0) < 1:
        return True
    if source_library_dir is None:
        return False
    directory = Path(source_library_dir).resolve(strict=True)
    previous_dir = report.get('source_library_dir')
    return (not previous_dir or directory != Path(previous_dir) or
            external_library_hashes(directory) != report.get('external_library_hashes', {}))


def source_library_arguments(project, original, previous, source_library_dir, work):
    arguments = []
    if previous.get('library_canonicalization_version', 0) >= 1:
        preserved = original / 'ad_source_libraries'
        index = preserved / 'index.json'
        if not index.is_file() or digest(index) != previous.get('source_library_index_sha256'):
            raise RuntimeError('AD source library snapshot index missing or changed: ' + str(index))
        arguments.extend(['--preserved-source-libraries', str(preserved)])
    else:
        # Older conversions archived flat inputs but left nested project library
        # directories in place. Resolve their aliases using the original tables.
        discovery = work / 'legacy-source-libraries'
        discovery.mkdir()
        for name in ('sym-lib-table', 'fp-lib-table'):
            if (original / name).is_file():
                shutil.copy2(original / name, discovery / name)
        if snapshot_source_libraries(project, discovery):
            arguments.extend(['--preserved-source-libraries', str(discovery / 'ad_source_libraries')])
    if source_library_dir is not None:
        directory = Path(source_library_dir).resolve(strict=True)
        if not directory.is_dir():
            raise ValueError('Expected an AD source library directory: ' + str(directory))
        arguments.extend(['--source-library-dir', str(directory)])
    return arguments


def editor_change_history(original, previous, metadata):
    # Every candidate starts from the flat import, so it needs earlier saves too.
    if 'editor_resave_sha256' in previous:
        saved=original/'editor-resave.json'
        if not saved.is_file() or digest(saved)!=previous['editor_resave_sha256']:
            raise RuntimeError('Preserved editor changes missing or modified: '+str(saved))
        changes=json.loads(saved.read_text(encoding='utf-8'))
    else:
        changes=[row for row in previous.get('preserved_derived_project_metadata',[])
                 if row['field']=='schematic.used_designators']
    changes.extend(row for row in metadata if row['field']!='serialization')
    return changes


def migrate(project,cli,nickname=None,repair_multitop_layout=False,source_library_dir=None):
    started=time.perf_counter()
    project=Path(project).absolute();safe_tree(project)
    project=project.resolve();cli=Path(cli).resolve()
    if project.name.casefold()=='ad2kicad_original_prj': raise ValueError('Original project is protected')
    relocate_legacy_artifacts(project,verify_output_hashes)
    marker=artifact_path(project,'AD2KICAD_REPORT.json')
    previous=json.loads(marker.read_text(encoding='utf-8'))
    nickname=check_nickname(nickname) if nickname is not None else report_nickname(previous)
    old_schema=previous.get('schema_version',1)
    if old_schema not in (1,2): raise ValueError('Expected a verified v1 or v2 project')
    stem=previous['project_name'];root_schematic=project/(stem+'.kicad_sch')
    if old_schema==1 and root_schematic.exists(): raise ValueError('Unexpected root schematic; close/recover any old GUI session')
    old_nickname = report_nickname(previous)
    upgrade_symbol_names = previous.get('symbol_naming_version', 0) == 0
    rebuild_libraries = library_rebuild_needed(previous, source_library_dir)
    if nickname != old_nickname and nickname.casefold() == old_nickname.casefold() and old_schema == 2:
        raise ValueError('Case-only library rename is unsupported on Windows; choose a distinct name')
    if old_schema==2 and not repair_multitop_layout:
        validate_layout(project,previous)
        if old_nickname == nickname and not upgrade_symbol_names and not rebuild_libraries:
            raise ValueError('Project already has the requested libraries and symbol names')
    metadata=verify_output_hashes(project,previous)
    if old_schema==1 and {p.name for p in (project/'00_sheet').iterdir()}!={Path(p).name for p in previous['output_hashes'] if p.startswith('00_sheet/')}:
        raise ValueError('Unexpected files in 00_sheet; preserve and review before migration')
    managed_roots=[stem+'.kicad_pcb',stem+'.kicad_pro',stem+'.kicad_sch','sym-lib-table','fp-lib-table']
    artifact_names=set(ARTIFACT_NAMES)
    artifact_names.update(path.name for path in marker.parent.glob('AD2KICAD_REPAIR-*.md') if path.is_file())
    artifact_relatives={artifact_path(project,name).relative_to(project).as_posix() for name in artifact_names}
    managed_roots += sorted(artifact_relatives)
    marker_relative=marker.relative_to(project).as_posix()
    for top in previous.get('top_level_sheets',[]):
        name=Path(top['filename']).name
        if name not in managed_roots: managed_roots.append(name)
    before_inventory=asset_inventory(project,managed_roots)
    original=project/previous['run_directory']/'input'
    original.resolve().relative_to(project/'_ad2kicad_work')
    for name,expected in previous['input_hashes'].items():
        if digest(original/name)!=expected: raise RuntimeError('Original snapshot hash mismatch: '+name)
    work=project/'_ad2kicad_work'/('migration_v2_'+time.strftime('%Y%m%d_%H%M%S')+'_'+str(time.time_ns()%1000000))
    candidate=work/'candidate';candidate.mkdir(parents=True)
    for name in previous['input_hashes']: shutil.copy2(original/name,candidate/name)
    old_mapping=json.loads(find_artifact(project,'AD2KICAD_MAPPING.json').read_text(encoding='utf-8'))
    restore_import_cache(original,candidate,old_mapping)
    supplement_registered_caches(project,candidate)
    preserved_models=preserve_model_manifest(project,previous,old_mapping,work/'preserved-models.json')
    command=[sys.executable,str(Path(__file__).with_name('organize_project.py')),'--project',str(candidate),'--kicad-cli',str(cli),'--library-name='+nickname]
    command += source_library_arguments(project, original, previous, source_library_dir, work)
    if preserved_models: command += ['--preserved-models',str(work/'preserved-models.json')]
    changes=editor_change_history(original,previous,metadata)
    if changes:
        saved=work/'editor-resave.json'
        write_json(saved,changes)
        command+=['--preserved-editor-changes',str(saved)]
    result=subprocess.run(command,capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=240)
    (work/'candidate-build.log').write_text(result.stdout+'\n'+result.stderr,encoding='utf-8')
    if result.returncode: raise RuntimeError('Candidate build failed; actual project unchanged; see '+str(work/'candidate-build.log'))
    updated=json.loads(artifact_path(candidate,'AD2KICAD_REPORT.json').read_text(encoding='utf-8'))
    if updated.get('library_canonicalization_version') != 1:
        raise RuntimeError('Candidate build did not apply source library selection and consolidation')
    if source_library_dir is None and previous.get('source_library_dir'):
        updated['source_library_dir'] = previous['source_library_dir']
        updated['external_library_hashes'] = previous['external_library_hashes']
    if upgrade_symbol_names and updated.get('symbol_naming_version') != 1:
        raise RuntimeError('Candidate build did not upgrade symbol names')
    require_models_preserved(old_mapping,json.loads(artifact_path(candidate,'AD2KICAD_MAPPING.json').read_text(encoding='utf-8')))
    if changes and updated.get('editor_resave_sha256')!=digest(work/'editor-resave.json'):
        raise RuntimeError('Candidate did not validate the preserved editor changes')
    if metadata: updated['preserved_derived_project_metadata']=metadata
    validate_layout(candidate,updated)
    if verify_output_hashes(project,previous)!=metadata or asset_inventory(project,managed_roots)!=before_inventory:
        raise RuntimeError('Concurrent asset addition/edit before publish; current project unchanged')
    # Preserve and verify complete old trees before editing any published asset.
    # Keep their directory bodies intact for editor/Explorer watch handles.
    backup=work/'before'
    preserved_inventory=preserve_managed(project,backup,managed_roots)
    if preserved_inventory!=before_inventory:
        raise RuntimeError('Concurrent asset change before publish; current project unchanged')
    keep_ad_backup = old_schema == 2 and old_nickname == nickname and not repair_multitop_layout
    try:
        sync_project_directories(candidate, project, backup, keep_ad_backup)
        for name in managed_roots:
            if name==marker_relative: continue
            # A candidate rebuild writes mapping/variants/missing models.
            # Retain historical setup/repair records and the current index
            # until their owning entrypoints explicitly regenerate them.
            if name in artifact_relatives and not (candidate/name).exists(): continue
            sync_root_file(candidate/name,project/name,backup/name)
        updated['run_directory']=(candidate/updated['run_directory']).relative_to(project).as_posix()
        updated['migration']={'from_schema':old_schema,'previous_library_name':old_nickname if old_schema==2 else 'AD2Kicad',
                              'repair_multitop_layout':repair_multitop_layout,
                              'previous_symbol_naming_version':previous.get('symbol_naming_version', 0),
                              'preserved_external_model_references':len(preserved_models),
                              'backup':backup.relative_to(project).as_posix(),
                              'root_sheet':stem+'.kicad_sch','seconds':round(time.perf_counter()-started,3)}
        if old_schema==1: updated['migration']['old_root_sheet']='00_sheet/'+stem+'.kicad_sch'
        validate_layout(project,updated)
        for rel,expected in updated['output_hashes'].items():
            if digest(project/rel)!=expected: raise RuntimeError('Publish hash mismatch: '+rel)
        write_json(marker,updated)
    except BaseException:
        # Preserve every partial-new byte before restoring, without renames.
        failed=work/'failed-publish'
        try:
            preserve_managed(project,failed,managed_roots)
            sync_project_directories(backup, project, failed, keep_ad_backup)
            for name in managed_roots:
                sync_root_file(backup/name,project/name,failed/name)
            if asset_inventory(project,managed_roots)!=before_inventory:
                raise RuntimeError('Restored assets differ from the verified backup')
        except BaseException as rollback_error:
            raise RuntimeError('Publication failed and automatic rollback needs recovery; '
                               'all completed backups remain at '+str(work)) from rollback_error
        raise
    if repair_multitop_layout:
        status = 'repaired_multitop_verified'
    elif old_schema == 1:
        status = 'migrated_v2_verified'
    elif old_nickname != nickname:
        status = 'renamed_v2_verified'
    elif rebuild_libraries:
        status = 'rebuilt_libraries_verified'
    else:
        status = 'upgraded_symbol_names_verified'
    return {'status':status,
            'library_name':nickname,'project':str(project),'seconds':round(time.perf_counter()-started,3),
            'root_schematic':stem+'.kicad_sch','child_schematic_count':updated['child_schematic_count'],
            'footprints':updated['unique_footprint_count'],'backup':str(backup)}


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project',type=Path,required=True);parser.add_argument('--kicad-cli',type=Path,required=True)
    parser.add_argument('--library-name',type=check_nickname)
    parser.add_argument('--source-library-dir',type=Path)
    args=parser.parse_args();print(json.dumps(migrate(args.project,args.kicad_cli,args.library_name,source_library_dir=args.source_library_dir),ensure_ascii=False,indent=2))
