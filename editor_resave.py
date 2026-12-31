"""Recognize the specific KiCad editor saves that can be replayed on a rebuilt project."""

import re
from itertools import groupby

from sexpr import Atom, Node, parse, quote


UUID = re.compile(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}')
PAGE = re.compile(r'[1-9][0-9]*')


def _tokens(item):
    if isinstance(item, Atom):
        return item.raw
    return tuple(_tokens(child) for child in item.items)


def _unfilled_stroke(item):
    return (isinstance(item, Node) and item.kind in ('arc', 'polyline')
            and [_tokens(n) for n in item.children('fill')] == [('fill', ('type', 'none'))])


def _unit_signature(unit):
    # KiCad reorders arcs within runs of unfilled strokes. Keep every polyline
    # in order, including its points, and keep filled graphics and pins in place.
    result = []
    for stroke, items in groupby(unit.items, key=_unfilled_stroke):
        if not stroke:
            result.extend(_tokens(item) for item in items)
            continue
        arcs = []
        for item in items:
            if item.kind == 'arc':
                arcs.append(_tokens(item))
            else:
                result.append(_tokens(item))
        result.extend(sorted(arcs, key=repr))
    return tuple(result)


def symbol_cache_signature(node, name):
    """Compare a definition and its cached copy under a common top-level name."""
    if node.kind != 'symbol' or len(node.items) < 2 or not isinstance(node.items[1], Atom):
        raise ValueError('Expected a named library symbol')
    return (node.items[0].raw, name, *(
        _unit_signature(item) if isinstance(item, Node) and item.kind == 'symbol' else _tokens(item)
        for item in node.items[2:]
    ))


def _document_signature(document):
    def element(item):
        if isinstance(item, Node) and item.kind == 'lib_symbols':
            # Unlike comparing cache against a library, preserve the exact ID here.
            _unique_children(item, 'symbol', lambda n: n.value())
            return tuple(symbol_cache_signature(child, child.items[1].raw)
                         if isinstance(child, Node) and child.kind == 'symbol' else _tokens(child)
                         for child in item.items)
        return _tokens(item)
    return tuple(element(item) for item in document.items)


def _unique_children(node, kind, key):
    indexed = {}
    for child in node.children(kind):
        identity = key(child)
        if not identity or identity in indexed:
            raise ValueError('Missing or duplicate ' + kind + ' identity')
        indexed[identity] = child
    return indexed


def _uuid(node):
    ids = node.children('uuid')
    if len(ids) != 1 or len(ids[0].items) != 2 or not UUID.fullmatch(ids[0].value()):
        raise ValueError('Expected one UUID')
    return ids[0].value()


def _removed_aliases(before, after, config):
    old = _unique_children(before, 'bus_alias', lambda n: n.value())
    new = _unique_children(after, 'bus_alias', lambda n: n.value())
    removed = {}
    for name, alias in old.items():
        if name in new:
            continue
        members = alias.child('members')
        if (len(alias.items) != 3 or members is not alias.items[2]
                or not members or not all(isinstance(x, Atom) for x in members.items[1:])):
            raise ValueError('Unexpected bus alias contents')
        values = [x.value for x in members.items[1:]]
        if config.get(name) != values:
            raise ValueError('Bus alias differs from project configuration')
        removed[name] = values
    if removed:
        before.items = [x for x in before.items if not (
            isinstance(x, Node) and x.kind == 'bus_alias' and x.value() in removed)]
    return removed


def _fold_datasheet(before, after):
    old = [n for n in before.children('property') if n.value().casefold() == 'datasheet']
    new = [n for n in after.children('property') if n.value().casefold() == 'datasheet']
    if len(old) == len(new):
        return False
    if (len(old) != 2 or {n.value() for n in old} != {'Datasheet', 'DATASHEET'}
            or len(new) != 1 or new[0].value() != 'Datasheet'):
        raise ValueError('Ambiguous Datasheet fields')
    empty, populated = before.prop('Datasheet'), before.prop('DATASHEET')
    if (len(empty.items) < 3 or not isinstance(empty.items[2], Atom)
            or empty.value(2) or not populated.value(2)):
        raise ValueError('Datasheet fold would discard or invent a value')
    # The editor retains the populated field including effects and position,
    # and writes it at the original standard Datasheet field's position.
    empty.items = [populated.items[0], empty.items[1], *populated.items[2:]]
    before.items = [x for x in before.items if x is not populated]
    return True


def _path_page(path, *, allow_placeholder=False):
    if (len(path.items) != 3 or not isinstance(path.items[1], Atom)
            or path.items[1].raw != quote(path.value())):
        raise ValueError('Unexpected sheet path')
    page = path.items[2]
    if (not isinstance(page, Node) or page.kind != 'page' or len(page.items) != 2
            or not isinstance(page.items[1], Atom) or page.items[1].raw != quote(page.value())
            or not (PAGE.fullmatch(page.value()) or allow_placeholder and page.value() == '#')):
        raise ValueError('Unexpected sheet page')
    return page


def _project_paths(sheet, project_name):
    instances = sheet.children('instances')
    if len(instances) > 1:
        raise ValueError('Ambiguous sheet instances')
    if not instances:
        return []
    projects = _unique_children(instances[0], 'project', lambda n: n.value())
    return projects[project_name].children('path') if project_name in projects else []


def _repair_sheet(before, after, project_name, doc_uuid, roots):
    old, new = (_project_paths(s, project_name) for s in (before, after))
    if [_tokens(n) for n in old] == [_tokens(n) for n in new]:
        return None
    if len(old) != 1 or len(new) != 1 or doc_uuid not in roots:
        raise ValueError('Cannot identify a unique top-level sheet association')
    path, saved = old[0], new[0]
    page, saved_page = _path_page(path, allow_placeholder=True), _path_page(saved)
    src, dst = path.value(), saved.value()
    if (not src.startswith('/') or not UUID.fullmatch(src[1:]) or src[1:] in roots
            or dst != '/' + doc_uuid):
        raise ValueError('Sheet path is not a stale root UUID correction')
    change = [src, page.value(), dst, saved_page.value()]
    path.items[1] = saved.items[1]
    page.items[1] = saved_page.items[1]
    return {project_name: [change]}


def _check_page_numbers(doc, project_name, doc_uuid):
    paths = [p for sheet in doc.children('sheet') for p in _project_paths(sheet, project_name)
             if p.value() == '/' + doc_uuid]
    paths.extend(p for section in doc.children('sheet_instances') for p in section.children('path')
                 if p.value() == '/')
    pages = [_path_page(p).value() for p in paths]
    if len(set(pages)) != len(pages):
        raise ValueError('Conflicting saved sheet pages')


def removable_font_flag(doc):
    """Find the disabled flag omitted by sch upgrade on an empty-cache schematic."""
    flags = doc.children('embedded_fonts')
    if doc.kind != 'kicad_sch' or len(flags) != 1 or _tokens(flags[0]) != ('embedded_fonts', 'no'):
        return None
    caches = doc.children('lib_symbols')
    if len(caches) != 1 or _tokens(caches[0]) != ('lib_symbols',):
        return None
    def has_font_or_attachment(node):
        return node.kind in ('face', 'embedded_files', 'embedded_file') or any(
            has_font_or_attachment(child) for child in node.children())
    return None if has_font_or_attachment(doc) else flags[0]


def schematic_resave(before_text, after_text, *, project_name, root_uuids, bus_aliases):
    """Return replayable state, or None if any other token or ordering changed."""
    roots = set(root_uuids.values() if isinstance(root_uuids, dict) else root_uuids)
    try:
        before, after = parse(before_text), parse(after_text)
        if before.kind != 'kicad_sch' or after.kind != 'kicad_sch':
            return None
        doc_uuid = _uuid(before)
        omitted_fonts = None
        if doc_uuid in roots and not after.children('embedded_fonts'):
            omitted_fonts = removable_font_flag(before)
            if omitted_fonts:
                before.items = [item for item in before.items if item is not omitted_fonts]
        aliases = _removed_aliases(before, after, bus_aliases)
        if aliases and doc_uuid not in roots:
            return None
        datasheets = []
        paths = {}
        for kind in ('symbol', 'sheet'):
            old = _unique_children(before, kind, _uuid)
            new = _unique_children(after, kind, _uuid)
            if old.keys() != new.keys():
                return None
            for identity, node in old.items():
                if kind == 'symbol':
                    if _fold_datasheet(node, new[identity]):
                        datasheets.append(identity)
                else:
                    change = _repair_sheet(node, new[identity], project_name, doc_uuid, roots)
                    if change:
                        paths[identity] = change
        if paths:
            _check_page_numbers(after, project_name, doc_uuid)
        if omitted_fonts and (paths or datasheets or aliases):
            return None
        if _document_signature(before) != _document_signature(after):
            return None
    except (ValueError, IndexError, AttributeError, RecursionError):
        return None
    state = {'sheet_paths': paths, 'datasheets': datasheets, 'removed_aliases': aliases}
    if omitted_fonts:
        state['omitted_disabled_fonts'] = True
    return state
