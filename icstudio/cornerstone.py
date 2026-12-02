"""CORNERSTONE photonic PDK adapter: a process folder -> a regular Studio technology package.

The CORNERSTONE cells (cell_GDS_conversion, from gdsfactory's cspdk) are read like any other
stock PDK: Project Hub / PDK manager registers a process folder, the scan below indexes it into a
checksummed package, and projects link it through the normal PDK switch. Each cell becomes a
catalog device (kind PDK, prefix X) placed and wired in the ordinary schematic editor.

Package root is the cell_GDS_conversion folder; a process ``<p>`` contributes::

    cspdk_lefdef/tests/gds_ref_<p>/<cell>.ports.json   cell outline and ports (gds2lefdef.py)
    cspdk/tests/gds_ref_<p>/<cell>.gds                  cell layout, for the router
    cspdk/cspdk/<p>/klayout/layers.lyp                  layer map (some processes have none)

Photonic data lives beside the electrical data, so electronic PDKs are unaffected:
``technology['photonic']`` names the platform, process, inferred LEF halo and the two folders;
each catalog entry carries ``entry['photonic']`` with the cell's ports.json record. Placement
attributes (orientation, fixed position, loss) are ordinary numeric PDK parameters.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path

PLATFORM = 'CORNERSTONE'
FAMILY = 'cornerstone'
DOCS = 'https://gdsfactory.github.io/cspdk/'
OPTICAL = 'optical'
ORIENTS = ('N', 'W', 'S', 'E', 'FN', 'FW', 'FS', 'FE')
AUTO = 'auto'
IDENT = re.compile(r'[A-Za-z_][A-Za-z0-9_]*\Z')
LEFDEF = 'cspdk_lefdef/tests/gds_ref_{p}'
GDS = 'cspdk/tests/gds_ref_{p}'
LYP = 'cspdk/cspdk/{p}/klayout/layers.lyp'
OPTICAL_COLOR = '#2a9d8f'

# Placement attributes Apollo reads from the netlist, edited like any device parameter.
PARAMETERS = {
    # 'auto': ApolloFlow chooses (Apollo itself never rotates or mirrors a cell).
    'orient': {'default': 'auto', 'choices': {**{o: i for i, o in enumerate(ORIENTS)}, AUTO: len(ORIENTS)},
               'unit': 'orientation (auto: chosen before placement)', 'photonic': True},
    'fixed': {'default': 'no', 'choices': {'no': 0, 'yes': 1}, 'unit': 'yes = keep x, y and orient (auto orient: N)',
              'photonic': True},
    'x': {'default': '0', 'unit': 'µm (fixed only)', 'photonic': True},
    'y': {'default': '0', 'unit': 'µm (fixed only)', 'photonic': True},
    'loss': {'default': '0', 'minimum': '0', 'unit': 'dB', 'photonic': True},
}

CATEGORIES = (('grating_coupler', 'Grating couplers'), ('graphene', 'Detectors and modulators'),
              ('photodiode', 'Detectors and modulators'), ('laser', 'Lasers'), ('splitter', 'Splitters'),
              ('spiral', 'Waveguides'), ('compass', 'Electrical'), ('fiber', 'Fiber and die'), ('die', 'Fiber and die'),
              ('mmi', 'MMIs'), ('mzi', 'MZIs'), ('ring', 'Rings'), ('coupler', 'Couplers'),
              ('crossing', 'Crossings'), ('heater', 'Heaters'), ('pad', 'Pads'), ('bend', 'Bends'),
              ('taper', 'Tapers'), ('trans', 'Tapers'), ('straight', 'Waveguides'), ('wire', 'Electrical'),
              ('metal', 'Electrical'))


def category(cell):
    name = cell.lower()
    return next((label for key, label in CATEGORIES if key in name), 'Photonic')


# ---------------------------------------------------------------- folders

def find_base(path):
    """The cell_GDS_conversion folder at or above ``path`` (has cspdk_lefdef/ and cspdk/)."""
    p = Path(path).resolve()
    for candidate in (p, *p.parents):
        if (candidate/'cspdk_lefdef'/'tests').is_dir() and (candidate/'cspdk').is_dir():
            return candidate
    return None


def processes(base):
    base = Path(base)
    return sorted(f.name[len('gds_ref_'):] for f in (base/'cspdk_lefdef'/'tests').glob('gds_ref_*')
                  if any(f.glob('*.ports.json')))


def detect(path):
    """(base, process) for a CORNERSTONE process folder, or None when ``path`` is not one.

    Accepts gds_ref_<p> in either test tree, cspdk/cspdk/<p>, or the conversion folder itself
    when it holds exactly one process.
    """
    p = Path(path).resolve()
    base = find_base(p)
    if base is None:
        return None
    found = processes(base)
    process = None
    for part in (p, *p.parents):
        if part == base: break
        name = part.name
        if name.startswith('gds_ref_') and name[len('gds_ref_'):] in found: process = name[len('gds_ref_'):]; break
        if part.parent.name == 'cspdk' and part.parent.parent.name == 'cspdk' and name in found: process = name; break
    if process is None:
        if len(found) == 1: process = found[0]
        else:
            raise ValueError('Select one CORNERSTONE process folder, for example cspdk_lefdef/tests/gds_ref_si220. '
                             'Processes here: '+', '.join(found)+'.')
    return base, process


# ---------------------------------------------------------------- cells and geometry (as verilog2yml.py)

def number(value, positive=False):
    if type(value) not in (int, float) or not math.isfinite(value) or (positive and value <= 0):
        raise ValueError('expected a finite number')
    return value


def validate_cell(cell, entry):
    """A ports.json record usable as a Verilog cell: identifier names and numeric geometry."""
    if not IDENT.fullmatch(str(cell)) or len(cell) > 128:
        raise ValueError('the cell name is not a Verilog identifier')
    if not isinstance(entry, dict):
        raise ValueError('invalid entry')
    size = entry.get('size')
    if not isinstance(size, list) or len(size) != 2:
        raise ValueError('missing size')
    for v in size: number(v, positive=True)
    if 'halo' in entry: number(entry['halo'])
    ports = entry.get('ports')
    if not isinstance(ports, list) or not 1 <= len(ports) <= 128:
        raise ValueError('needs 1-128 ports')
    names = set()
    for p in ports:
        if not isinstance(p, dict) or not IDENT.fullmatch(str(p.get('name', ''))) or p['name'].casefold() in names:
            raise ValueError('ports need distinct Verilog identifier names')
        names.add(p['name'].casefold())
        for key in ('x', 'y', 'orientation'): number(p.get(key))
        if not isinstance(p.get('port_type', OPTICAL), str):
            raise ValueError('invalid port type')
    return entry


def edge_distance(p, w, h):
    """Distance of a pin to the cell edge its orientation faces."""
    return {0: w-p['x'], 90: h-p['y'], 180: p['x'], 270: p['y']}[int(round(p['orientation'])) % 360]


def inferred_halo(cells):
    """verilog2yml's halo: the smallest optical pin-to-edge distance over the whole library."""
    best = None
    for entry in cells.values():
        w, h = entry['size']
        for p in entry['ports']:
            if p.get('port_type', OPTICAL) == OPTICAL and int(round(p['orientation'])) % 90 == 0:
                d = edge_distance(p, w, h)
                best = d if best is None else min(best, d)
    return round(best, 6) if best is not None else 0.0


def side(orientation):
    """The symbol side a port faces: right, top, left or bottom (screen y grows downward)."""
    return ('right', 'top', 'left', 'bottom')[int(round(float(orientation)/90)) % 4]


def default_symbol(cell, entry):
    """A resistor-sized square: body ±40, pins at ±50 on the side each port faces.

    Ports keep their physical order along each side. A side with more than four ports grows
    the square at a 20-unit pin pitch (10 beyond 45 ports, to stay within ±500). Optical stubs
    are drawn in teal, electrical ones in the normal ink; the device and cell names sit inside.
    """
    sides = {s: [] for s in ('left', 'right', 'top', 'bottom')}
    for p in entry['ports']:
        sides[side(p.get('orientation', 0))].append(p)
    # Top to bottom on the vertical sides (physical y up), left to right on the horizontal ones.
    for s in ('left', 'right'): sides[s].sort(key=lambda p: (-p['y'], p['x']))
    for s in ('top', 'bottom'): sides[s].sort(key=lambda p: (p['x'], -p['y']))
    def offsets(n):
        # A 20-unit pitch (10 for very wide sides), centred and on the 10-unit grid.
        pitch = 20 if n <= 45 else 10
        start = -10*round((n-1)*pitch/20)
        return [start+i*pitch for i in range(n)]
    def half(n):  # 4 pins fit in ±40, then the side grows with its pins
        return max([40]+[abs(t)+10 for t in offsets(n)])
    hy = half(max(len(sides['left']), len(sides['right'])))
    hx = half(max(len(sides['top']), len(sides['bottom'])))
    pins, meta, prims = {}, {}, [{'kind': 'rect', 'points': [[-hx, -hy], [hx, hy]]}]
    for s, ports in sides.items():
        for t, p in zip(offsets(len(ports)), ports):
            if s == 'left': pin, edge, label = [-hx-10, t], [-hx, t], [-hx+8, t]
            elif s == 'right': pin, edge, label = [hx+10, t], [hx, t], [hx-8, t]
            elif s == 'top': pin, edge, label = [t, -hy-10], [t, -hy], [t, -hy+7]
            else: pin, edge, label = [t, hy+10], [t, hy], [t, hy-7]
            pins[p['name']] = pin
            optical = p.get('port_type', OPTICAL) == OPTICAL
            stub = {'kind': 'line', 'points': [pin, edge]}
            if optical: stub.update(color=OPTICAL_COLOR, line_width=2.5)
            prims.append(stub)
            prims.append({'kind': 'text', 'points': [label, [label[0]+1, label[1]+1]], 'text': p['name'],
                          'font_size': 4, 'hcenter': True, 'vcenter': True})
            meta[p['name']] = {'direction': 'inout' if optical else 'passive', 'role': 'signal' if optical else 'analog'}
    # Device name and cell name inside the square (a resistor's side captions would overlap it).
    prims.append({'kind': 'text', 'points': [[0, -7], [1, -6]], 'text': '@name', 'font_size': 7, 'bold': True,
                  'hcenter': True, 'vcenter': True})
    prims.append({'kind': 'text', 'points': [[0, 8], [1, 9]], 'text': '@model', 'font_size': 4,
                  'hcenter': True, 'vcenter': True})
    return {'pins': pins, 'pin_order': [p['name'] for p in entry['ports']], 'pin_meta': meta,
            'attributes': {'photonic_cell': cell}, 'primitives': prims}


def port_types(entry):
    return {p['name']: p.get('port_type', OPTICAL) for p in entry['ports']}


# ---------------------------------------------------------------- package scan

def layer_table(path, cells):
    """Layers from the process .lyp, else from the layers the cells' ports name."""
    if path is not None and path.is_file():
        from .pdk_import import read_lyp
        layers = read_lyp(path)
        if layers: return layers
    layers, seen = [], set()
    for entry in cells.values():
        for p in entry['ports']:
            m = re.fullmatch(r'L(\d+)_(\d+)', str(p.get('layer', '')))
            if not m or (int(m[1]), int(m[2])) in seen: continue
            seen.add((int(m[1]), int(m[2])))
            name = re.sub(r'[^A-Za-z0-9_]', '_', str(p.get('layer_name') or 'L'+m[1]+'_'+m[2]))
            if not re.match('[A-Za-z_]', name): name = 'L_'+name
            if any(l['name'] == name for l in layers): name += '_'+m[1]+'_'+m[2]
            layers.append(dict(name=name, gds=int(m[1]), datatype=int(m[2]), color='#68a6f4', width=0, space=0))
    if not layers:
        layers.append(dict(name='WG', gds=1, datatype=0, color='#68a6f4', width=0, space=0))
    return layers


def scan(path, progress=lambda message: None):
    """The package manifest for one CORNERSTONE process (same shape as pdk_import.scan_local)."""
    from .model import example, digest, file_digest
    hit = detect(path)
    if hit is None:
        raise ValueError('Not a CORNERSTONE folder: select cspdk_lefdef/tests/gds_ref_<process>.')
    base, process = hit
    progress(f'Reading CORNERSTONE {process} cells…')
    lefdef, gds, lyp = (base/LEFDEF.format(p=process), base/GDS.format(p=process), base/LYP.format(p=process))
    files, cells, skipped = {}, {}, []
    for f in sorted(lefdef.glob('*.ports.json')):
        try:
            data = json.loads(f.read_text(encoding='utf-8'))
            if not isinstance(data, dict): raise ValueError('not a JSON object')
            for cell, entry in data.items():
                cells[cell] = validate_cell(cell, entry)
        except (OSError, ValueError) as exc:
            skipped.append(f'{f.name}: {exc}')
        files[f.relative_to(base).as_posix()] = file_digest(f)
    if not cells:
        raise ValueError(f'{lefdef} has no usable <cell>.ports.json files.')
    for f in sorted(gds.glob('*.gds')) if gds.is_dir() else []:
        files[f.relative_to(base).as_posix()] = file_digest(f)
    if lyp.is_file(): files[lyp.relative_to(base).as_posix()] = file_digest(lyp)
    for pattern in ('LICENSE*', 'NOTICE*', 'README*'):
        for f in (base/'cspdk').glob(pattern):
            if f.is_file(): files[f.relative_to(base).as_posix()] = file_digest(f)
    halo = inferred_halo(cells)
    tech = example('empty')['pdk']
    tech.update(name=f'{PLATFORM} · {process}', revision='', family=FAMILY, documentation=DOCS,
                status='photonic cell library · placement and routing through ApolloFlow · no SPICE models',
                layers=layer_table(lyp if lyp.is_file() else None, cells),
                simulation={'includes': [], 'devices': {}, 'catalog': {}},
                photonic={'platform': PLATFORM, 'process': process, 'halo': halo,
                          'lefdef': LEFDEF.format(p=process), 'gds': GDS.format(p=process) if gds.is_dir() else ''})
    catalog = tech['simulation']['catalog']
    progress('Indexing photonic cells…')
    for cell, entry in sorted(cells.items()):
        source = LEFDEF.format(p=process)+f'/{cell}.ports.json'
        if source not in files:
            source = next(r for r in files if r.endswith('.ports.json') and r.startswith(LEFDEF.format(p=process)))
        layout = GDS.format(p=process)+f'/{cell}.gds'
        photonic = {k: entry[k] for k in ('size', 'ports', 'cell', 'origin_shift', 'halo') if k in entry}
        photonic['gds'] = layout if layout in files else ''
        catalog[cell] = {'label': cell, 'kind': 'PDK', 'category': category(cell), 'source': source,
                         'model': cell, 'prefix': 'X', 'pin_order': [p['name'] for p in entry['ports']],
                         'parameters': json.loads(json.dumps(PARAMETERS)), 'emit_parameters': {},
                         'parameter_scale': {}, 'symbol': default_symbol(cell, entry), 'model_source': source,
                         'photonic': photonic, 'unavailable': '',
                         'notes': ['CORNERSTONE '+process+' photonic cell; '
                                   f'{entry["size"][0]:g} × {entry["size"][1]:g} µm with its LEF halo.']}
    from .catalog import validate_catalog
    validate_catalog({'simulation': {'catalog': catalog}})
    for note in skipped: progress('Skipped '+note)
    revision = digest({'files': files, 'technology': tech})[:16]
    tech['revision'] = revision
    return {'schema': 1, 'id': f'{FAMILY}-{process}', 'revision': revision, 'source_root': str(base),
            'family': FAMILY, 'files': files, 'technology': tech}


# ---------------------------------------------------------------- project queries

def is_photonic(technology):
    return isinstance((technology or {}).get('photonic'), dict)


def cell_entry(technology, device):
    """The catalog entry of a photonic PDK device, or None for any other device."""
    ref = device.get('model_ref')
    if not ref or not is_photonic(technology): return None
    entry = technology.get('simulation', {}).get('catalog', {}).get(ref.get('device'))
    return entry if entry and isinstance(entry.get('photonic'), dict) else None


def package_path(technology, rel):
    """A package file or folder on this computer ('' when the package has none)."""
    root = technology.get('package_root', '')
    return str(Path(root)/rel) if root and rel else ''
