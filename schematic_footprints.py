"""Preserve schematic-only footprints from project import caches and Altium libraries."""
from __future__ import annotations

from collections import defaultdict
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import tempfile

from sexpr import parse
from netlist_compat import read_netlist


def _hash(path):
    return sha256(path.read_bytes()).hexdigest()


def _inside(path, root):
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _project_libraries(input_dir, project_root):
    table = input_dir / 'fp-lib-table'
    if not table.is_file():
        return [], []
    caches = []
    altium = []
    for library in parse(table.read_text(encoding='utf-8')).children('lib'):
        kind, options, uri = (library.child(key) for key in ('type', 'options', 'uri'))
        if kind is None or uri is None or kind.value() not in ('KiCad', 'Altium Designer'):
            continue
        value = uri.value().replace('${KIPRJMOD}', str(project_root)).replace('\\', '/')
        # Other variables, network shares and URL schemes are not local import
        # caches. Resolving the real path also contains symlink/junction escapes.
        if re.search(r'\$\{|\$\(|%[^%]+%|://', value) or value.startswith('//'):
            continue
        path = Path(value)
        if not path.is_absolute():
            path = project_root / path
        path = Path(os.path.abspath(path))
        if not _inside(path, project_root) or not _inside(path.resolve(), project_root):
            continue
        if library.child('disabled') is not None:
            continue
        if kind.value() == 'KiCad':
            flags = re.split(r'[|;]', options.value()) if options else []
            if 'kicad_import_cache=1' in {flag.strip() for flag in flags} and path.is_dir():
                name = library.child('name')
                caches.append((name.value() if name else '', path))
        elif path.suffix.lower() == '.pcblib' and path.is_file():
            name = library.child('name')
            if name and name.value():
                altium.append((name.value(), path))
    return caches, altium


def _trusted_caches(input_dir, project_root):
    return [path for _, path in _project_libraries(input_dir, project_root)[0]]


def pcb_associated_symbol_uuids(input_dir, board, baselines, fp_report):
    """Resolve repeated component designators using the original PCB sheetfile."""
    board_refs = {row['reference'] for row in fp_report['footprint_map']}
    components = defaultdict(list)
    for baseline in baselines.values():
        for comp in read_netlist(baseline).findall('./components/comp'):
            ref = comp.attrib['ref']
            if ref in board_refs:
                components[ref].append(comp)
    repeated = {ref for ref, group in components.items() if len(group) > 1}
    if not repeated:
        return {}

    def sheet_basename(path):
        return path.replace('\\', '/').rsplit('/', 1)[-1]

    board_sheets = defaultdict(list)
    for fp in parse(board.read_text(encoding='utf-8')).children('footprint'):
        ref = fp.prop('Reference')
        if ref and ref.value(2) in repeated:
            sheet = fp.child('sheetfile')
            board_sheets[ref.value(2)].append(sheet_basename(sheet.value()) if sheet else '')
    unit_files = defaultdict(list)
    for source in sorted(input_dir.glob('*.kicad_sch')):
        for instance in parse(source.read_text(encoding='utf-8')).children('symbol'):
            ref, uuid = instance.prop('Reference'), instance.child('uuid')
            if ref and uuid and ref.value(2) in repeated:
                unit_files[ref.value(2), uuid.value()].append(source.name)

    result = {}
    for ref in sorted(repeated):
        sheets = board_sheets[ref]
        if len(sheets) != 1 or not sheets[0]:
            raise ValueError('Duplicate component lacks a unique PCB sheetfile: ' + ref)
        seen_units = set()
        matches = []
        for comp in components[ref]:
            units = comp.findtext('tstamps', '').split()
            if (not units or seen_units.intersection(units) or
                    any(len(unit_files[ref, unit]) != 1 for unit in units)):
                # Reused sheets can export the same unit UUID at different
                # hierarchy paths. A sheet filename cannot separate those copies.
                raise ValueError('Duplicate component has ambiguous schematic units: ' + ref)
            seen_units.update(units)
            files = {unit_files[ref, unit][0] for unit in units}
            sheet = comp.find("property[@name='Sheetfile']")
            if sheet is not None and sheet_basename(sheet.get('value', '')) not in files:
                raise ValueError('Duplicate component has conflicting schematic sheetfile: ' + ref)
            if sheets[0] in files:
                matches.append(units)
        if len(matches) != 1:
            raise ValueError('Duplicate component has no unique match for PCB sheetfile: '
                             + ref + ' (' + sheets[0] + ')')
        result[ref] = matches[0]
    return result


def _required_sources(input_dir, fp_report):
    by_reference = {row['reference'] for row in fp_report['footprint_map'] if row.get('reference')}
    board_rows = [row for row in fp_report['footprint_map'] if row.get('functional_sha256') and row.get('old_name')]
    schematic_ids = defaultdict(set)
    associated = fp_report.get('pcb_associated_symbol_uuids', {})
    import_alias = (Path(fp_report['source_pcb']).stem + '-import-fps').casefold()
    by_name = defaultdict(set)
    for row in fp_report['footprint_map']:
        name = row.get('old_name', '').rsplit(':', 1)[-1]
        if name:
            by_name[name].add(row['library_id'])
    required = defaultdict(list)
    for file in sorted(input_dir.glob('*.kicad_sch')):
        document = parse(file.read_text(encoding='utf-8'))
        for instance in document.children('symbol'):
            reference = instance.prop('Reference')
            reference = reference.value(2) if reference else ''
            uuid = instance.child('uuid')
            original = instance.prop('Footprint')
            original = original.value(2) if original else ''
            if reference.startswith('#'):
                continue
            if reference in by_reference and (reference not in associated or (uuid and uuid.value() in associated[reference])):
                if original:
                    schematic_ids[reference].add(original)
                continue
            name = original.rsplit(':', 1)[-1]
            if not name or (not board_rows and len(by_name[name]) == 1):
                continue
            if name in ('.', '..') or any(char in name for char in '/\\\x00'):
                raise ValueError('Invalid schematic footprint source name: ' + original)
            required[name].append({'file': file.name, 'uuid': uuid.value() if uuid else '',
                                   'reference': reference, 'source_footprint': original})
    for row in board_rows:
        original = row['old_name']
        name = original.rsplit(':', 1)[-1]
        if not name or name in ('.', '..') or any(ch in name for ch in '/\\\x00'):
            continue
        board_alias = original.rpartition(':')[0].casefold()
        if not board_alias or board_alias == import_alias:
            linked = {value for value in schematic_ids[row['reference']]
                      if value.rpartition(':')[0].casefold() not in ('', import_alias)
                      and value.rpartition(':')[2].casefold() == name.casefold()}
            if len({value.casefold() for value in linked}) > 1:
                raise ValueError('Conflicting schematic footprint source IDs for PCB reference '
                                 + row['reference'] + ': ' + ', '.join(sorted(linked)))
            if linked:
                original = min(linked)
        required[name].append({'scope': 'pcb', 'uuid': row['uuid'], 'reference': row['reference'],
                               'source_footprint': original})
    return required


def _select_sources(required, caches, altium, import_alias, project_root, folded_members=False):
    selected = defaultdict(list)
    altium_members = {}
    aliases = {name.casefold() for alias, path in altium for name in (alias, path.stem, path.name)}
    cache_aliases = {alias.casefold() for alias, _ in caches}
    for name, instances in sorted(required.items()):
        # The importer can label a footprint with the project-wide alias.
        # An actual library nickname restricts the search to that registration.
        by_source_id = defaultdict(list)
        for instance in instances:
            by_source_id[instance['source_footprint']].append(instance)
        for source_id, group in sorted(by_source_id.items()):
            qualifier = source_id.rpartition(':')[0].casefold()
            matches = set()
            for registered_name, path in altium:
                if qualifier and qualifier not in (registered_name.casefold(), path.stem.casefold(),
                                                    path.name.casefold(), import_alias.casefold()):
                    continue
                if path not in altium_members:
                    import pcbnew
                    from extract_footprints import native_directory
                    plugin = pcbnew.PCB_IO_MGR.FindPlugin(pcbnew.PCB_IO_MGR.ALTIUM_DESIGNER)
                    with native_directory(path.parent):
                        altium_members[path] = set(plugin.FootprintEnumerate(path.name))
                members = altium_members[path]
                match = [name] if name in members else [m for m in members if folded_members and name.casefold() == m.casefold()]
                matches.update((member, path) for member in match)
            exact_matches = {(member, path) for member, path in matches if member == name}
            if exact_matches:
                matches = exact_matches
            if len(matches) > 1:
                raise ValueError('Ambiguous project Altium footprint: ' + source_id + '; sources: '
                                 + ', '.join(str(path) + '/' + member for member, path in sorted(matches)))
            if matches:
                member, path = next(iter(matches))
                selected[member, path, 'altium_pcblib'].extend(group)
                continue
            if qualifier in aliases and qualifier not in cache_aliases:
                # An explicitly named Altium library lacking the member does not
                # establish its identity in another library's KiCad cache.
                continue
            eligible = [library for alias, library in caches if qualifier not in cache_aliases or alias.casefold() == qualifier]
            available = {source.resolve() for library in eligible for source in [library / (name + '.kicad_mod')]
                         if source.is_file() and _inside(source.resolve(), project_root)}
            if len(available) > 1:
                raise ValueError('Ambiguous project import-cache footprint: ' + name + '; sources: '
                                 + ', '.join(map(str, sorted(available))))
            if available:
                path = next(iter(available))
                selected[path.stem, path, 'project_import_cache'].extend(group)
    return [(name, instances, path, kind) for (name, path, kind), instances in sorted(selected.items())]


def _source_snapshot(source, kind, input_dir, project_root, inputs, source_index, raw, digest):
    source_root = input_dir / 'ad_source_libraries'
    if kind == 'altium_pcblib' and _inside(source, source_root):
        key = source.relative_to(source_root).as_posix()
        entry = source_index[key]
        if entry['sha256'] != digest:
            raise ValueError('Altium source snapshot checksum differs from its index: ' + key)
        relative = key[len('project/'):] if key.startswith('project/') else 'ad_source_libraries/' + key
        return source, source.relative_to(input_dir), relative, Path(entry['original_path'])
    relative = source.relative_to(project_root).as_posix()
    snapshot_relative = Path('imported_footprints') / relative
    if kind == 'altium_pcblib' and input_dir / relative in inputs:
        snapshot_relative = Path(relative)
    snapshot = input_dir / snapshot_relative
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    if not snapshot.exists():
        snapshot.write_bytes(raw)
    if _hash(snapshot) != digest:
        raise ValueError('Footprint library snapshot differs from source: ' + str(snapshot))
    return snapshot, snapshot_relative, relative, source


def _name_for_source(base, members, owners, used):
    # Reuse an extracted name only if every owner belongs to this source.
    # This also handles a single board name subsequently tied to two AD libraries.
    if members:
        if base.casefold() not in used:
            return base
        owned = [name for name, uuids in owners.items() if uuids and uuids.issubset(members)]
        if owned:
            return min(owned, key=lambda name: (name != base, -len(owners[name]), name))
    name = base
    if name.casefold() in used:
        base += '_Source' if members else '_Schematic'
        name = base
    index = 2
    while name.casefold() in used:
        name = base + '_Variant' + str(index)
        index += 1
    return name


def _publish_board_source(row, board_members, definitions, pretty, output_root):
    """Retain exact extracted representatives before replacing their library binding."""
    native_id = row['library_id']
    archived = {}
    for instance in board_members:
        old_id = instance['library_id']
        former = definitions[old_id]
        exact_match = instance['geometry_sha256'] == row['geometry_sha256']
        functional_match = instance['functional_sha256'] == row['functional_sha256']
        if not exact_match and not instance.get('archived_variant'):
            if instance['geometry_sha256'] != former['geometry_sha256']:
                raise RuntimeError('Unarchived board footprint differs from its extracted representative: ' + old_id)
            old_name = former['footprint_name']
            relative = Path('AD_lib_bak/footprint_variants') / old_name / (old_name + '_BoardOriginal.kicad_mod')
            archive = output_root / relative
            archive.parent.mkdir(parents=True, exist_ok=True)
            if old_id not in archived:
                original = (pretty / (old_name + '.kicad_mod')).read_bytes()
                if archive.exists() and archive.read_bytes() != original:
                    raise RuntimeError('Conflicting board footprint archive: ' + str(archive))
                if not archive.exists():
                    archive.write_bytes(original)
                archived[old_id] = archive
            instance['archived_variant'] = relative.as_posix()
        instance.update(footprint_name=row['footprint_name'], library_id=native_id,
                        library_geometry_sha256=row['geometry_sha256'], library_functional_sha256=row['functional_sha256'],
                        library_graphics_match=exact_match, library_functional_match=functional_match,
                        mapping_basis=row['source_kind'], library_source_uuid=row['uuid'])


def extend_import_cache(input_dir, project_root, output_root, fp_report, nickname,
                        kicad_cli=None, preserved_models=None, source_libraries=None):
    """Supplement the extraction report with verified project library members."""
    input_dir = Path(input_dir).resolve()
    project_root = Path(project_root).resolve()
    output_root = Path(output_root).resolve()
    if not re.fullmatch(r'[A-Za-z0-9_-]+', nickname):
        raise ValueError('Library nickname must be alphanumeric, underscore or hyphen')
    inputs = {path: _hash(path) for path in input_dir.iterdir() if path.is_file()}
    required = _required_sources(input_dir, fp_report)
    caches, altium = _project_libraries(input_dir, project_root) if required else ([], [])
    if source_libraries is not None:
        altium = [(alias, Path(path).resolve()) for alias, path in source_libraries]
    import_alias = Path(fp_report['source_pcb']).stem + '-import-fps' if altium else ''
    selected = _select_sources(required, caches, altium, import_alias, project_root,
                               folded_members=source_libraries is not None)
    fp_report['schematic_cache_footprints'] = []
    fp_report['source_footprint_matches'] = []
    fp_report['footprint_library_sources'] = []
    fp_report['schematic_cache_model_reference_count'] = 0
    fp_report['schematic_cache_missing_model_count'] = 0
    fp_report['schematic_cache_missing_model_reference_count'] = 0
    fp_report['schematic_cache_new_model_asset_count'] = 0
    if not selected:
        if any(_hash(path) != digest for path, digest in inputs.items()):
            raise RuntimeError('Original project input changed during cache discovery')
        return fp_report

    # Keep pcbnew optional for projects that need no cache supplementation.
    import pcbnew
    from extract_footprints import (canonical, functional_tree, geometry_digest,
                                    native_directory, native_path, normalized_duplicate,
                                    parse_sexpr, slug, tree_digest)
    from model_assets import ModelCollector

    source_pcb = Path(fp_report['source_pcb']).resolve()
    pcb_digest = _hash(source_pcb)
    collector = ModelCollector(source_pcb, output_root, nickname, project_root,
                               kicad_cli, preserved_models)
    # A cache's absent embedded payload must never borrow a same-name board
    # payload. External resolution still uses original PCB project variables.
    collector.board_embedded = {}
    collector.footprint_embedded = {}
    collector.assets = list(fp_report.get('model_assets', []))
    collector._by_hash = {asset['sha256']: asset for asset in collector.assets}
    initial_assets = len(collector.assets)
    pretty = output_root / (nickname + '.pretty')
    pretty.mkdir(parents=True, exist_ok=True)
    used = {path.stem.casefold() for path in pretty.glob('*.kicad_mod')}
    used.update(row['footprint_name'].casefold() for row in fp_report.get('unique_footprints', []))
    owners = defaultdict(set)
    board_by_uuid = {}
    for board_row in fp_report['footprint_map']:
        name = board_row['library_id'].rsplit(':', 1)[-1]
        used.add(name.casefold())
        owners[name].add(board_row['uuid'])
        board_by_uuid[board_row['uuid']] = board_row
    initial_defs = {row['library_id']: row for row in fp_report.get('unique_footprints', [])}
    board_sources = []
    index_file = input_dir / 'ad_source_libraries' / 'index.json'
    source_index = {row['path']: row for row in json.loads(index_file.read_text(encoding='utf-8'))['libraries']} if index_file.is_file() else {}
    native = pcbnew.PCB_IO_KICAD_SEXPR()
    source_hashes = {}
    snapshots = {}
    rows = []
    missing = []

    with tempfile.TemporaryDirectory(prefix='ad2cache_') as temporary:
        scratch = Path(temporary)
        source_library = scratch / 'source.pretty'
        native_library = scratch / 'verified.pretty'
        roundtrip_library = scratch / 'roundtrip.pretty'
        for folder in (source_library, native_library, roundtrip_library):
            folder.mkdir()
        for source_name, instances, source, source_kind in selected:
            raw = None
            if source not in snapshots:
                raw = source.read_bytes()
                source_hashes[source] = sha256(raw).hexdigest()
                snapshots[source] = _source_snapshot(source, source_kind, input_dir, project_root, inputs,
                                                      source_index, raw, source_hashes[source])
            source_digest = source_hashes[source]
            snapshot, snapshot_relative, source_relative, original_source = snapshots[source]
            identity = 'import-cache:' + source_relative
            if source_kind == 'altium_pcblib':
                identity = 'altium-pcblib:' + source_relative + ':' + source_name
            if source_kind == 'altium_pcblib':
                plugin = pcbnew.PCB_IO_MGR.FindPlugin(pcbnew.PCB_IO_MGR.ALTIUM_DESIGNER)
                with native_directory(snapshot.parent):
                    loaded = plugin.FootprintLoad(snapshot.name, source_name)
            else:
                if raw is None:
                    raw = snapshot.read_bytes()
                (source_library / '__source__.kicad_mod').write_bytes(raw)
                with native_directory(scratch):
                    loaded = native.FootprintLoad(native_path(source_library), '__source__')
            if loaded is None:
                raise ValueError('Native footprint load failed: ' + source_relative + ' / ' + source_name)
            copy = normalized_duplicate(loaded)
            if source_kind == 'altium_pcblib':
                # KiCad's Altium reader converts embedded STEP payloads in memory.
                # Serialize the member to feed those payloads to the same collector.
                with native_directory(scratch):
                    native.FootprintSave(native_path(source_library), copy)
                document = parse((source_library / '__candidate__.kicad_mod').read_text(encoding='utf-8'))
            else:
                document = parse(raw.decode('utf-8'))
            collector.pcb = original_source
            collector.footprint_embedded[identity] = collector._embedded(document)
            models = [collector.collect(identity, index, model.m_Filename)
                      for index, model in enumerate(copy.Models())]
            native_models = copy.Models()
            transforms = [(str(model.m_Offset), str(model.m_Rotation), str(model.m_Scale))
                          for model in native_models]
            for index, model in enumerate(native_models):
                model.m_Filename = models[index]['target']
                native_models[index] = model
            if [model.m_Filename for model in copy.Models()] != [model['target'] for model in models]:
                raise RuntimeError('Cache model path rewrite failed: ' + source_relative)
            if [(str(model.m_Offset), str(model.m_Rotation), str(model.m_Scale))
                    for model in copy.Models()] != transforms:
                raise RuntimeError('Cache model transformation changed: ' + source_relative)
            with native_directory(scratch):
                native.FootprintSave(native_path(native_library), copy)
            canonical_text = (native_library / '__candidate__.kicad_mod').read_text(encoding='utf-8')
            geometry = geometry_digest(canonical_text)
            functional = tree_digest(functional_tree(canonical(parse_sexpr(canonical_text), root=True)))
            members = {instance['uuid'] for instance in instances if instance.get('scope') == 'pcb'}
            schematic_instances = [instance for instance in instances if instance.get('scope') != 'pcb']
            name = _name_for_source(slug(source_name), members, owners, used)
            # Mixed provenances can share the extracted geometry. Assign the
            # original name to the final source only when it owns every
            # remaining instance, so no unbound board geometry is displaced.
            owners.pop(name, None)
            for key in list(owners):
                owners[key] = owners[key] - members
                if not owners[key]:
                    del owners[key]
            used.add(name.casefold())
            copy.SetFPIDAsString(nickname + ':' + name)
            copy.SetValue(name)
            with native_directory(scratch):
                native.FootprintSave(native_path(native_library), copy)
            saved = native_library / (name + '.kicad_mod')
            if geometry_digest(saved.read_text(encoding='utf-8')) != geometry:
                raise RuntimeError('Cache geometry changed during library save: ' + name)
            with native_directory(scratch):
                verified = native.FootprintLoad(native_path(native_library), name)
                if verified is None or verified.GetPadCount() != copy.GetPadCount():
                    raise RuntimeError('Native cache footprint roundtrip failed: ' + name)
                if verified.GetPath().AsString() or any(pad.GetNetCode() for pad in verified.Pads()):
                    raise RuntimeError('Board identity leaked into cache footprint: ' + name)
                if [model.m_Filename for model in verified.Models()] != [model['target'] for model in models]:
                    raise RuntimeError('Cache model paths changed after native load: ' + name)
                if [(str(model.m_Offset), str(model.m_Rotation), str(model.m_Scale))
                        for model in verified.Models()] != transforms:
                    raise RuntimeError('Cache model transforms changed after native load: ' + name)
                native.FootprintSave(native_path(roundtrip_library), verified)
            roundtrip = roundtrip_library / (name + '.kicad_mod')
            if geometry_digest(roundtrip.read_text(encoding='utf-8')) != geometry:
                raise RuntimeError('Complete cache geometry changed after native roundtrip: ' + name)
            destination = pretty / (name + '.kicad_mod')
            status = ('missing_from_source' if not models else
                      'collected' if all(model['status'] == 'collected' for model in models)
                      else 'missing_assets')
            row = {'source_name': source_name, 'source_kind': source_kind,
                   'source_ids': sorted({instance['source_footprint'] for instance in instances}),
                   'source_file': str(original_source), 'source_relative': source_relative,
                   'input_relative': snapshot_relative.as_posix(), 'source_sha256': source_digest,
                   'uuid': identity, 'footprint_name': name, 'library_id': nickname + ':' + name,
                   'library_file': str(destination), 'library_sha256': _hash(saved),
                   'geometry_sha256': geometry, 'functional_sha256': functional,
                   'pad_count': copy.GetPadCount(), 'instances': schematic_instances,
                   'model_status': status, 'model_references': models, 'approximate_model': False}
            if members:
                board_members = [board_by_uuid[uuid] for uuid in sorted(members)]
                _publish_board_source(row, board_members, initial_defs, pretty, output_root)
                row['board_uuids'] = sorted(members)
                row['board_functional_overrides'] = [instance['uuid'] for instance in board_members
                                                     if not instance['library_functional_match']]
                board_sources.append(row)
                if schematic_instances:
                    fp_report['source_footprint_matches'].append({
                        'source_ids': sorted({instance['source_footprint'] for instance in schematic_instances}),
                        'source_kind': source_kind, 'library_id': row['library_id']})
            else:
                rows.append(row)
            destination.write_bytes(saved.read_bytes())
            if _hash(destination) != row['library_sha256']:
                raise RuntimeError('Verified source footprint changed during publish: ' + name)
            if not models:
                missing.append({'uuid': identity, 'reference': '', 'old_name': source_name,
                                'library_id': row['library_id'], 'scope': 'schematic_cache',
                                'reason': 'No 3D model entry in original library footprint'})
            for model in models:
                if model['status'] == 'missing':
                    missing.append(dict(model, uuid=identity, reference='', old_name=source_name,
                                        library_id=row['library_id'], scope='schematic_cache'))

    collector.verify()
    for path, digest in inputs.items():
        if _hash(path) != digest:
            raise RuntimeError('Original project input changed during cache extraction: ' + str(path))
    for path, digest in source_hashes.items():
        if _hash(path) != digest:
            raise RuntimeError('Original import-cache source changed: ' + str(path))
    if _hash(source_pcb) != pcb_digest:
        raise RuntimeError('Original PCB changed during cache extraction')

    fp_report['footprint_library_sources'] = board_sources
    fp_report['schematic_cache_footprints'] = rows
    fp_report['schematic_cache_model_reference_count'] = sum(len(row['model_references']) for row in rows)
    fp_report['schematic_cache_missing_model_count'] = len({row['uuid'] for row in missing})
    fp_report['schematic_cache_missing_model_reference_count'] = sum(row.get('status') == 'missing' for row in missing)
    fp_report['schematic_cache_new_model_asset_count'] = len(collector.assets) - initial_assets
    fp_report['model_assets'] = collector.assets
    fp_report['collected_model_count'] = len(collector.assets)
    fp_report['model_mode'] = 'collected' if collector.assets else 'empty'
    fp_report.setdefault('missing_models', []).extend(missing)
    if board_sources:
        board_ids = {row['library_id'] for row in board_by_uuid.values()}
        replaced = {row['library_id'] for row in board_sources}
        for old_id in initial_defs.keys() - board_ids:
            (pretty / (initial_defs[old_id]['footprint_name'] + '.kicad_mod')).unlink()
        fp_report['unique_footprints'] = [row for lid, row in initial_defs.items() if lid in board_ids - replaced]
        fp_report['unique_footprint_count'] = len(board_ids)
        by_reference = defaultdict(list)
        for board_row in board_by_uuid.values():
            if board_row['reference']:
                by_reference[board_row['reference']].append(board_row)
        fp_report['by_reference'] = dict(by_reference)
        fp_report['unreferenced_footprints'] = [r for r in board_by_uuid.values() if not r['reference']]
        by_uid = board_by_uuid.values()
        fp_report['instance_library_graphics_differences'] = sum(not r['library_graphics_match'] for r in by_uid)
        fp_report['functional_mapping_mismatch_count'] = sum(not r['library_functional_match'] for r in by_uid)
        fp_report['verified']['all_instance_pad_numbering_and_functional_signatures_match_library'] = not fp_report['functional_mapping_mismatch_count']
        fp_report['verified']['source_library_bindings_and_board_overrides_recorded'] = True
        fp_report['true_pad_variants'] = [v for v in fp_report.get('true_pad_variants', [])
                                         if nickname + ':' + v['footprint_name'] in board_ids - replaced]
    fp_report['unique_footprint_count'] += len(rows)
    for row in rows + board_sources:
        board_members = [board_by_uuid[uid] for uid in row.get('board_uuids', [])]
        fp_report.setdefault('unique_footprints', []).append({
            **{key: row[key] for key in ('footprint_name', 'library_id', 'geometry_sha256',
                                        'functional_sha256', 'pad_count', 'library_file',
                                        'model_status', 'model_references', 'approximate_model')},
            'source_uuids': row.get('board_uuids', [row['uuid']]), 'source_names': row['source_ids'],
            'references': sorted({instance['reference'] for instance in board_members + row['instances'] if instance['reference']}),
            'representative_reference': '', 'representative_uuid': row['uuid'],
            'source_geometry_variant_count': len({instance['geometry_sha256'] for instance in board_members}) or 1,
            'scope': 'board_source_library' if board_members else 'schematic_cache',
        })
    fp_report.setdefault('verified', {}).update(
        schematic_cache_sources_unchanged=True, schematic_cache_native_geometry_roundtrip=True,
        schematic_cache_model_transforms_and_assets=True)
    return fp_report
