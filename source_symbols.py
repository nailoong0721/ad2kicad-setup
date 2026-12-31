"""Match the placed symbol against the original Altium library member."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile

from sexpr import edits, parse, semantic


def source_member_name(old_id):
    """Recognize the names KiCad generates for rotated/mirrored Altium symbols."""
    qualifier, _, name = old_id.rpartition(':')
    match = re.fullmatch(r'root_\d+_(?:mirrored_)?(.+)_' + re.escape(qualifier)
                         + (r'(?:_\d+)?' if qualifier == '*' else r'\.schlib(?:_\d+)?'), name, re.IGNORECASE)
    return match.group(1) if match else name


def member_shape(node, overrides):
    """Retain all unit bodies, styles, pin semantics and non-instance settings."""
    stem = node.value().rsplit(':', 1)[-1]
    parts = []
    for child in node.children():
        if child.kind == 'property' and child.value() in overrides | {'ki_fp_filters'}:
            continue
        data = semantic(child)
        if child.kind == 'symbol':
            if not child.value().startswith(stem + '_'):
                raise ValueError('Unexpected symbol unit name: ' + child.value())
            data[1] = child.value()[len(stem):]
        parts.append(data)
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False,
                                     separators=(',', ':')).encode('utf-8')).hexdigest()


def _coordinate(data, quarter_turns):
    x, y = Decimal(data[1]), Decimal(data[2])
    for _ in range(quarter_turns):
        x, y = -y, x
    return [data[0], str(x.normalize()) if x else '0', str(y.normalize()) if y else '0']


def _primitive(node, turns):
    data = semantic(node)
    if node.kind not in {'polyline', 'bezier', 'arc', 'rectangle', 'circle', 'pin'}:
        # Text alignment and embedded graphics require their own transformations.
        return None if turns else data
    for index, part in enumerate(data):
        if not isinstance(part, list):
            continue
        if part[0] == 'pts':
            points = [_coordinate(point, turns) for point in part[1:]]
            # An open stroke has the same path in either traversal direction.
            data[index] = ['pts', *min(points, points[::-1])]
        elif part[0] in ('start', 'mid', 'end', 'center', 'at'):
            pos = _coordinate(part, turns)
            if part[0] == 'at':
                pos.append(str((int(part[3]) + turns*90) % 360))
            data[index] = pos
    if node.kind == 'rectangle':
        start = next(i for i, item in enumerate(data) if isinstance(item, list) and item[0] == 'start')
        end = next(i for i, item in enumerate(data) if isinstance(item, list) and item[0] == 'end')
        for axis in (1, 2):
            data[start][axis], data[end][axis] = sorted([data[start][axis],data[end][axis]],key=Decimal)
    return data


def placed_body(node, turns=0):
    """Exact unit/pin/geometry in the sheet cache's local frame, independent of draw order."""
    stem = node.value().rsplit(':', 1)[-1]
    result = []
    for child in node.children():
        if child.kind == 'property':
            continue
        if child.kind != 'symbol':
            result.append(semantic(child))
            continue
        body = [_primitive(primitive, turns) for primitive in child.children()]
        if None in body:
            return None
        result.append(['symbol', child.value()[len(stem):], *sorted(body, key=repr)])
    return json.dumps(sorted(result, key=repr), ensure_ascii=False,separators=(',', ':'))


def placed_properties(source_text, source, placed_text, placed, overrides):
    """Keep placed metadata and use source defaults for instance-owned fields."""
    offset = source.start
    properties = []
    for prop in placed.children('property'):
        original = source.prop(prop.value()) if prop.value() in overrides else None
        properties.append(source_text[original.start:original.end] if original
                          else placed_text[prop.start:prop.end])
    replacements = [(p.start-offset, p.end-offset, '') for p in source.children('property')]
    first = source.children('property')
    index = first[0].start-offset if first else source.items[1].end-offset
    replacements.append((index, index, '\n' + '\n'.join(properties) + '\n'))
    text = edits(source_text[source.start:source.end], replacements)
    return text, parse(text)


class SymbolSources:
    def __init__(self, libraries, cli, audit_dir):
        self.libraries = defaultdict(set)
        for nickname, path in libraries:
            self.libraries[nickname.casefold()].add(Path(path).resolve())
        self.cli = cli
        self.audit_dir = Path(audit_dir)
        self.loaded = {}
        self.matches = {}

    def _load(self, path):
        if path not in self.loaded:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            parent = self.audit_dir / 'source-symbols'
            parent.mkdir(parents=True, exist_ok=True)
            directory = Path(tempfile.mkdtemp(prefix=path.stem + '-', dir=parent))
            output = directory / 'converted.kicad_sym'
            args = [str(self.cli), 'sym', 'upgrade', '--output', str(output), str(path)]
            try:
                result = subprocess.run(args, capture_output=True, text=True, encoding='utf-8',
                                        errors='replace', timeout=180)
                (directory / 'conversion.log').write_text(result.stdout + '\n' + result.stderr,
                                                          encoding='utf-8')
                if result.returncode:
                    raise ValueError('KiCad exit code ' + str(result.returncode))
                text = output.read_text(encoding='utf-8-sig')
                root = parse(text)
                if root.kind != 'kicad_symbol_lib' or not root.children('symbol'):
                    raise ValueError('Empty or invalid converted symbol library')
                members = defaultdict(list)
                for node in root.children('symbol'):
                    members[node.value().replace(' ', '_')].append(node)
                self.loaded[path] = (text, members, digest, '')
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                self.loaded[path] = ('', {}, digest, str(exc))
        return self.loaded[path]

    def match(self, old_id, placed, allow_rotation):
        shape = placed_body(placed)
        key = (old_id, shape, allow_rotation)
        if key not in self.matches:
            self.matches[key] = self._match(old_id, shape, allow_rotation)
        return self.matches[key]

    def _match(self, old_id, shape, allow_rotation):
        nickname = old_id.rpartition(':')[0].casefold()
        # Named source libraries retain their namespace. A project-wide Altium
        # import ID can refer to any of the supplied libraries.
        paths = self.libraries.get(nickname, set())
        if not paths and (nickname in ('','*') or nickname.endswith('-altium-import')):
            paths = {path for group in self.libraries.values() for path in group}
        if not paths:
            return None, {'symbol_source': 'schematic_cache', 'source_fallback_reason': 'no_matching_library'}
        name = source_member_name(old_id)
        matches = []
        failed = []
        for path in sorted(paths):
            text, members, digest, error = self._load(path)
            if error:
                failed.append({'file': str(path), 'error': error})
            candidates = members.get(name.replace(' ', '_'), [])
            exact = [node for node in candidates if node.value() == name]
            for node in exact or candidates:
                matches.append((path, text, node, digest))
        reason = 'source_member_missing'
        if failed:
            reason = 'source_conversion_failed'
        elif len(matches) > 1:
            reason = 'ambiguous_source_member'
        elif matches:
            path, text, node, digest = matches[0]
            for turns in range(4 if allow_rotation else 1):
                if not node.child('extends') and placed_body(node, turns) == shape:
                    return (text, node), {'symbol_source': 'altium_schlib', 'source_file': str(path),
                                          'source_symbol': node.value(), 'source_sha256': digest,
                                          'source_rotation_degrees': turns * 90}
            reason = 'placed_definition_differs'
        metadata = {'symbol_source': 'schematic_cache', 'source_fallback_reason': reason}
        if failed:
            metadata['source_conversion_errors'] = failed
        return None, metadata


def prepare_symbol_sources(libraries, cli, audit_dir):
    return SymbolSources(libraries, cli, audit_dir)


def rotate_instance_fields(instance, rotation):
    """Change the local symbol frame while preserving sheet text and its anchors."""
    at = instance.child('at')
    old_angle = int(at.value(3))
    new_angle = (old_angle + rotation) % 360
    replacements = [(at.items[3].start, at.items[3].end, str(new_angle))]
    opposite = {'left': 'right', 'right': 'left', 'top': 'bottom', 'bottom': 'top'}
    for prop in instance.children('property'):
        position = prop.child('at')
        if not position or len(position.items) != 4:
            continue
        old_text = int(position.value(3))
        new_text = (old_text + rotation) % 180
        replacements.append((position.items[3].start, position.items[3].end, str(new_text)))
        # KiCad draws text upright. When the field's full frame flips 180 degrees,
        # both stored alignment directions must flip to retain its sheet anchor.
        effects = prop.child('effects')
        justify = effects.child('justify') if effects else None
        if justify and (old_angle + old_text - new_angle - new_text) % 360 == 180:
            for atom in justify.items[1:]:
                if atom.value in opposite:
                    replacements.append((atom.start, atom.end, opposite[atom.value]))
    return replacements


def preserve_unit_netlist_values(text, values):
    """Keep KiCad's baseline BOM choice when units with one reference disagree.

    The native exporter may choose a different instance after library consolidation.
    Give the baseline-valued instance the first slot for that reference, retaining
    every complete placed unit. Native netlist verification checks the final choice.
    """
    groups = defaultdict(list)
    for unit in parse(text).children('symbol'):
        ref = unit.prop('Reference').value(2)
        if ref in values:
            groups[ref].append(unit)
    edits_to_make = []
    for ref, units in groups.items():
        ordered = sorted(units, key=lambda u: u.prop('Value').value(2) != values[ref])
        for old, new in zip(units, ordered):
            if old is not new:
                edits_to_make.append((old.start, old.end, text[new.start:new.end]))
    return edits(text, edits_to_make)
