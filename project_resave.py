"""Preserve verified editor save changes across rebuilds from the AD input."""
import json
from pathlib import Path

from replay_resave import apply_schematic_resave


def sheet_order(value):
    if isinstance(value, list) and all(
        isinstance(row, list) and len(row) == 2 and all(isinstance(s, str) for s in row)
        for row in value
    ):
        return sorted(value)
    return None


def project_changes(before, after):
    """Recognize only a sheet-list permutation and KiCad's designator cache."""
    changes = []
    old_cache = before.get('schematic', {})
    new_cache = after.get('schematic', {})
    if old_cache.get('used_designators') != new_cache.get('used_designators') or (
        ('used_designators' in old_cache) != ('used_designators' in new_cache)
    ):
        present = 'used_designators' in new_cache
        value = new_cache.pop('used_designators', None)
        if any(v is not None and not isinstance(v, str) for v in (value, old_cache.get('used_designators'))):
            return None
        changes.append({'field': 'schematic.used_designators', 'before': old_cache.pop('used_designators', None),
                        'after': value, 'present': present})
    if before.get('sheets') != after.get('sheets'):
        rows = sheet_order(before.get('sheets'))
        if rows is None or rows != sheet_order(after.get('sheets')):
            return None
        changes.append({'field': 'sheets', 'after': after['sheets']})
        after['sheets'] = before['sheets']
    if json.dumps(before, sort_keys=True) != json.dumps(after, sort_keys=True):
        return None
    return changes


def replay_changes(output, project_name, changes):
    """Run before the candidate's layout, native netlist, ERC and hash checks."""
    settings_file = output / (project_name + '.kicad_pro')
    settings = json.loads(settings_file.read_text(encoding='utf-8'))
    schematics = {p.name: p for p in [*output.glob('*.kicad_sch'), *(output/'00_sheet').glob('*.kicad_sch')]}
    for change in changes:
        field = change['field']
        if field == 'schematic_resave':
            path = schematics[Path(change['file']).name]
            aliases = settings.get('schematic', {}).get('bus_aliases', {})
            if any(aliases.get(key) != members for key, members in change['state']['removed_aliases'].items()):
                raise ValueError('Project bus alias differs from preserved schematic: ' + path.name)
            text = path.read_text(encoding='utf-8')
            path.write_text(apply_schematic_resave(text, change['state']), encoding='utf-8')
        elif change['file'] == settings_file.name and field == 'sheets':
            rows = sheet_order(settings.get('sheets'))
            if rows is None or rows != sheet_order(change['after']):
                raise ValueError('Rebuilt project sheet list differs from the saved project')
            settings['sheets'] = change['after']
        elif change['file'] == settings_file.name and field == 'schematic.used_designators':
            if change.get('present', change['after'] is not None):
                settings['schematic']['used_designators'] = change['after']
            else:
                settings['schematic'].pop('used_designators', None)
        else:
            raise ValueError('Unknown editor change for ' + change['file'])
    settings_file.write_text(json.dumps(settings, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
