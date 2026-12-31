"""Replay verified KiCad save changes on the newly generated schematic."""
from editor_resave import removable_font_flag
from sexpr import Atom, edits, parse, replace_atom


def _one(nodes, description):
    matches = list(nodes)
    if len(matches) != 1:
        raise ValueError(f'Expected one {description} in the rebuilt schematic, found {len(matches)}')
    return matches[0]


def _sheet_changes(sheet, projects):
    instances = _one(sheet.children('instances'), 'sheet instances section')
    for name, records in projects.items():
        project = _one((p for p in instances.children('project') if p.value() == name),
                       f'sheet project {name!r}')
        paths = project.children('path')
        for old_path, old_page, new_path, new_page in records:
            path = _one((p for p in paths if p.value() == old_path), f'sheet path {old_path!r}')
            page = _one(path.children('page'), 'sheet page')
            if page.value() != old_page:
                raise ValueError(f'Page of rebuilt sheet path {old_path!r} differs from the verified page')
            yield replace_atom(path.items[1], new_path)
            yield replace_atom(page.items[1], new_page)


def _datasheet_changes(symbol, text):
    fields = [p for p in symbol.children('property') if p.value().casefold() == 'datasheet']
    standard = _one((p for p in fields if p.value() == 'Datasheet'), 'Datasheet field')
    imported = _one((p for p in fields if p.value() == 'DATASHEET'), 'DATASHEET field')
    if len(fields) != 2 or standard.value(2) or not imported.value(2):
        raise ValueError('Datasheet fields in rebuilt symbol cannot be merged without losing a value')
    # The rebuilt symbol may use a new orientation. Keep its field placement and effects.
    replacement = text[imported.start:imported.items[1].start] + '"Datasheet"' + text[imported.items[1].end:imported.end]
    yield standard.start, standard.end, replacement
    yield imported.start, imported.end, ''


def _indexed_instances(doc, kind, expected):
    matches = {}
    for instance in doc.children(kind):
        identifiers = instance.children('uuid')
        if not any(node.value() in expected for node in identifiers):
            continue
        uuid = _one(identifiers, f'{kind} UUID').value()
        if uuid in matches:
            raise ValueError(f'Duplicate {kind} UUID in rebuilt schematic: {uuid}')
        matches[uuid] = instance
    missing = set(expected).difference(matches)
    if missing:
        raise ValueError(f'Missing {kind} UUID in rebuilt schematic: {sorted(missing)}')
    return matches


def apply_schematic_resave(text, state):
    """Apply per-file changes previously compared with the hash-verified output snapshot."""
    if not any(state.values()):
        return text
    doc = parse(text)
    replacements = []
    if state.get('omitted_disabled_fonts') and doc.children('embedded_fonts'):
        flag = removable_font_flag(doc)
        if flag is None:
            raise ValueError('Rebuilt schematic no longer has a removable embedded_fonts flag')
        replacements.append((flag.start, flag.end, ''))
    sheet_paths = state.get('sheet_paths', {})
    for uuid, sheet in _indexed_instances(doc, 'sheet', sheet_paths).items():
        replacements.extend(_sheet_changes(sheet, sheet_paths[uuid]))
    for symbol in _indexed_instances(doc, 'symbol', set(state.get('datasheets', []))).values():
        replacements.extend(_datasheet_changes(symbol, text))
    # The classifier also checked the surviving alias definition in .kicad_pro.
    for name, expected in state.get('removed_aliases', {}).items():
        alias = _one((a for a in doc.children('bus_alias') if a.value() == name), f'bus alias {name!r}')
        members = _one(alias.children('members'), 'bus alias members')
        if (len(alias.items) != 3 or any(not isinstance(m, Atom) for m in members.items[1:])
                or [m.value for m in members.items[1:]] != expected):
            raise ValueError(f'Rebuilt bus alias differs from the verified project alias: {name}')
        replacements.append((alias.start, alias.end, ''))
    return edits(text, replacements)
