"""Photonic cells: placement and routing of a cell's photonic circuit. No Qt dependency.

A photonic circuit is drawn in a cell's ordinary schematic with devices from a photonic PDK
(CORNERSTONE, see ``cornerstone.py``), linked like any electronic PDK. The schematic's optical
nets become the structural Verilog that ApolloFlow's verilog2yml reads (``schematic_verilog``).
A cell can instead hold hand-written or imported Verilog. A cell may have both a schematic and
its own Verilog, with different netlists; ``source`` chooses which one the netlist, placement
and routing use, and switching back and forth keeps both (``set_source``).

The cell's flow state is a ``photonic`` record next to the usual ports/devices/shapes, the way an
RTL cell carries ``digital``; schematic cells get it on their first photonic edit or run::

    cell['photonic'] = {
      'version': 1,
      'design': 'ring_bank',                 # Verilog module / Apollo design name
      'source': 'schematic' | 'verilog',     # which design the flow uses (older records: inferred)
      'sources': {'verilog': str, 'netlist': str, 'picplace': str},   # '' = absent; the stored
                                             # Verilog is kept, but unused, while 'source' is
                                             # 'schematic' (that Verilog is generated, not stored)
      'netlist_from': <hash of the Verilog the netlist was generated from> | None,
      'options': {...},                      # cell library, verilog2yml, placer and router options
    }
    cell['photonic_views'] = {'Placement': {...}, 'Routing': {...}}   # bound run results

Sources are project-owned text, so they are saved, undone and recovered with the project.
Runs work in ``<jobs_dir>/<project id>/photonics/<cell id>/`` (inputs/, place/, route/);
whether a step is current is decided by content hashes, not file times.
"""
import hashlib
import json
import re
import shutil
from pathlib import Path

from . import apolloflow as flow
from .model import NAME, digest, uid

VERSION = 1
SOURCES = ('verilog', 'netlist', 'picplace')
DESIGN_SOURCES = ('schematic', 'verilog')
DESIGN_SOURCE_LABELS = dict(schematic='Schematic', verilog='Verilog netlist')
SOURCE_LABELS = dict(verilog='Verilog netlist', netlist='Apollo netlist (YAML)', picplace='Placer config')
VIEWS = ('Placement', 'Routing')
OPTION_DEFAULTS = dict(lefdef='', cells='', halo=None, port_halo=0.0, cell_halo=0.0, util=0.3, aspect=3.0,
                       gap=20.0, place_args='', route_args='', bend_radius=0.0, wg_radius=5.0, die_area='',
                       auto_orient=True)
BOOL_OPTIONS = ('auto_orient',)
PATH_OPTIONS = ('lefdef', 'cells')
TEXT_OPTIONS = ('lefdef', 'cells', 'place_args', 'route_args', 'die_area')
VERILOG_KEYWORDS = {'module', 'endmodule', 'wire', 'input', 'output', 'inout', 'reg', 'assign', 'begin', 'end',
                    'always', 'initial', 'if', 'else', 'case', 'for', 'while', 'parameter', 'function', 'task'}
HEADER = '// Generated from the schematic of {cell} in IC Design Studio. Edit the schematic, not this text.'
MAX_SOURCE_BYTES = 16*1024*1024
IDENT = re.compile(r'[A-Za-z_][A-Za-z0-9_]*\Z')
HASH = re.compile(r'[0-9a-f]{64}\Z')

STEPS = ('inputs', 'place', 'route')
MISSING, READY, DONE, STALE, FAILED = 'missing', 'ready', 'done', 'stale', 'failed'

# Apollo's placer settings for small photonic netlists, with a target density that leaves
# LiDAR room to route.
DEFAULT_PICPLACE = {
    'yaml_input': [],
    'gpu': 1,
    'num_bins_x': 128,
    'num_bins_y': 128,
    'macro_place_stages': [dict(num_bins_x=128, num_bins_y=128, iteration=1300, learning_rate=0.001,
                                wirelength='weighted_average', optimizer='nesterov')],
    'global_place_stages': [dict(num_bins_x=128, num_bins_y=128, iteration=500, Lsub_iteration=1,
                                 learning_rate=1, learning_rate_decay=0.995, wirelength='cosWA',
                                 alpha=1.4, optimizer='nesterov', optimize_mode='svbb')],
    'optimizer': 'nesterov', 'optimize_mode': 'bb', 'alpha': 1.4, 'theta_margin': 0, 'task_id': 0,
    'target_density': 0.3, 'density_weight': 8e-05, 'gamma': 20, 'random_seed': 1000,
    'ignore_net_degree': 100, 'enable_fillers': 1, 'filler_size': 4, 'gp_noise_ratio': 1.25,
    'global_place_flag': 1, 'legalize_flag': 1, 'detailed_place_flag': 0,
    'detailed_place_engine': 'thirdparty/ntuplace_4dr', 'detailed_place_command': '-nolegal -nodetail',
    'stop_overflow': 0.01, 'dtype': 'float32', 'plot_flag': 1, 'random_center_init_flag': 1,
    'sort_nets_by_degree': 0, 'num_threads': 8, 'sol_file_format': 'DEF',
    'routability_opt_flag': False, 'pcb_net_crossing': False, 'pcb_crossing_weight': 10.0,
    'enable_constraints': True, 'constraint_scheduler': 'cosine', 'sharpness': 1, 'net_spacing': True,
    'basic_spacing': 0, 'crossing_space': True, 'enable_port_halo': False, 'check_crossing': True,
    'spread_port': False, 'resize_filler': False, 'resize_iteration': 600, 'enable_symmetry': True,
    'symmetry_weight': 1, 'scale_down_movable_nodes': False,
    # Orientation step of ApolloFlow/apollo_patch (stock Apollo ignores the key): cells can be
    # reversed or mirrored while they are placed; explicit orientations are kept.
    'orient_opt_flag': 1,
}


# ---------------------------------------------------------------- records

def slug(name):
    """A Verilog module / Apollo design name for a cell name."""
    text = re.sub(r'[^A-Za-z0-9_]+', '_', str(name).strip()).strip('_')
    if not text:
        raise ValueError('Enter a name with at least one letter or digit.')
    return ('p_'+text if text[0].isdigit() else text)[:64]


def text_hash(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def default_picplace_text():
    return json.dumps(DEFAULT_PICPLACE, indent=4)+'\n'


def default_record(design, verilog='', source='verilog'):
    return dict(version=VERSION, design=design, source=source,
                sources=dict(verilog=verilog, netlist='', picplace=default_picplace_text()),
                netlist_from=None, options=dict(OPTION_DEFAULTS))


def cell_record(project, cell):
    """The cell's flow record; a photonic schematic without one reads as the defaults."""
    if 'photonic' in cell: return cell['photonic']
    return default_record(slug(cell['name']), source='schematic') if schematic_devices(project, cell) else None


def record(project, cid):
    """The record to edit, inside a Studio commit: created for a photonic schematic."""
    cell = find_cell(project, cid)
    if cell is None: return None
    if 'photonic' not in cell and schematic_devices(project, cell):
        cell['photonic'] = default_record(slug(cell['name']), source='schematic')
    return cell.get('photonic')


def find_cell(project, cid):
    return next((c for c in project['cells'] if c['id'] == cid), None)


def photonic_cells(project):
    """Cells with a photonic circuit: photonic devices in the schematic, or a Verilog record."""
    return [c for c in project['cells'] if 'photonic' in c or schematic_devices(project, c)]


def design_source(project, cell, rec=None):
    """'schematic' or 'verilog': the design the netlist, placement and routing are made from."""
    rec = rec or cell.get('photonic')
    if rec and rec.get('source') in DESIGN_SOURCES: return rec['source']
    return 'schematic' if schematic_devices(project, cell) else 'verilog'   # records before 'source'


def is_schematic(project, cell):
    """True when the cell's flow uses its schematic (not its own Verilog)."""
    return design_source(project, cell) == 'schematic'


def set_source(project, cid, source):
    """Choose the cell's design source (inside a Studio commit). Both designs are kept.

    The first switch to Verilog starts the Verilog from the schematic's netlist, when the cell
    has no Verilog of its own yet. Netlist, placement and routing then read as stale until they
    are run again from the chosen design.
    """
    if source not in DESIGN_SOURCES:
        raise ValueError('The design source is "schematic" or "verilog".')
    cell = find_cell(project, cid)
    if cell is None: return None
    if 'photonic' not in cell:
        cell['photonic'] = default_record(slug(cell['name']), source=design_source(project, cell))
    rec = cell['photonic']
    if source == 'verilog' and not rec['sources']['verilog'].strip() and schematic_devices(project, cell):
        try:
            text = schematic_verilog(project, cell, rec)
            rec['sources']['verilog'] = text.replace(
                HEADER.format(cell=cell['name']),
                f'// Started from the schematic of {cell["name"]}; edited here independently of it.', 1)
        except ValueError:
            pass
    rec['source'] = source
    return rec


def options(rec):
    """Options with defaults filled in (older records may lack newer keys)."""
    return {**OPTION_DEFAULTS, **rec.get('options', {})}


def unique_name(project, name):
    taken = {c['name'].casefold() for c in project['cells']}
    if name.casefold() not in taken: return name
    i = 2
    while f'{name}_{i}'.casefold() in taken: i += 1
    return f'{name}_{i}'


def new_cell(project, name, rec):
    """Append a Verilog photonic cell to the project (inside a Studio commit); returns its id."""
    name = str(name).strip()
    if not NAME.fullmatch(name) or any(c['name'].casefold() == name.casefold() for c in project['cells']):
        raise ValueError('Choose a unique cell name: letters, digits, "_", ".", "$" or "-", starting with a letter.')
    cid = uid()
    project['cells'].append(dict(id=cid, name=name, ports=[], devices=[], shapes=[],
                                 photonic=rec))
    return cid


# ---------------------------------------------------------------- schematic -> Verilog

def schematic_devices(project, cell):
    """[(device, catalog entry)] for the cell's photonic PDK devices."""
    from .cornerstone import cell_entry, is_photonic
    tech = project.get('pdk', {})
    if not is_photonic(tech): return []
    found = []
    for d in cell.get('devices', []):
        entry = cell_entry(tech, d)
        if entry is not None: found.append((d, entry))
    return found


def identifier(name, taken, prefix):
    """A Verilog identifier for a schematic name, unique within ``taken`` (casefolded)."""
    text = re.sub(r'[^A-Za-z0-9_]', '_', str(name)) or prefix
    if not re.match(r'[A-Za-z_]', text) or text in VERILOG_KEYWORDS: text = prefix+'_'+text
    text = text[:60]; candidate, i = text, 2
    while candidate.casefold() in taken: candidate, i = f'{text}_{i}', i+1
    taken.add(candidate.casefold())
    return candidate


def die_area(text):
    if text in ('', None): return None
    parts = [p.strip() for p in str(text).split(',')]
    try: values = [float(p) for p in parts]
    except ValueError: values = []
    if len(values) != 4 or values[2] <= values[0] or values[3] <= values[1]:
        raise ValueError('Die area must be "xl,yl,xh,yh" with xh > xl and yh > yl (µm).')
    return values


def _fmt(value):
    return f'{value:g}' if isinstance(value, float) else str(value)


def _attrs(pairs):
    items = [f'{k} = "{v}"' if isinstance(v, str) else f'{k} = {_fmt(v)}' for k, v in pairs if v not in (None, '')]
    return f'(* {", ".join(items)} *)' if items else ''


def schematic_verilog(project, cell, rec=None):
    """The structural Verilog verilog2yml reads, from the cell's schematic.

    Photonic devices become instances of their PDK cell. A net joining two optical ports is a
    waveguide; an optical port alone on its net is left open. Electrical ports and all other
    devices stay electrical and are not part of the optical netlist. Raises ValueError, naming
    the net, when the schematic cannot be a photonic netlist.
    """
    from .catalog import parameter_values
    from .cornerstone import ORIENTS, OPTICAL, port_types
    rec = rec or cell_record(project, cell)
    devices = schematic_devices(project, cell)
    if not devices:
        raise ValueError(cell['name']+' has no photonic devices in its schematic.')
    photonic = {d['id']: (d, entry) for d, entry in devices}
    members = {}
    for d in cell['devices']:
        types = port_types(photonic[d['id']][1]['photonic']) if d['id'] in photonic else {}
        for pin, net in d['nets'].items():
            members.setdefault(net, []).append((d, pin, types.get(pin)))
    taken = set(VERILOG_KEYWORDS); names = {}
    for d, _ in devices: names[d['id']] = identifier(d['name'], taken, 'u')
    wires, net_of = [], {}
    for net, pins in members.items():
        optical = [(d, pin) for d, pin, kind in pins if kind == OPTICAL]
        if not optical: continue
        label = ', '.join(f'{d["name"]}.{pin}' for d, pin, _ in pins)
        others = [f'{d["name"]}.{pin}' for d, pin, kind in pins if kind != OPTICAL]
        if others:
            raise ValueError(f'Net {net} joins an optical port to {", ".join(others)}: optical ports connect only to '
                             'other optical ports.')
        if len(optical) > 2:
            raise ValueError(f'Net {net} joins {len(optical)} optical ports ({label}): a waveguide joins exactly two. '
                             'Use a splitter for fan-out.')
        if len(optical) == 2:
            # Unlabelled nets carry generated names (N_<id>_<pin>, open_...): name the waveguide after
            # its first port instead, so Apollo's reports stay readable. Labels are kept.
            auto = re.match(r'(N|open)_', net)
            wire = identifier(f'wg_{optical[0][0]["name"]}_{optical[0][1]}' if auto else net, taken, 'wg')
            wires.append(wire)
            for d, pin in optical: net_of[(d['id'], pin)] = wire
    if not wires:
        raise ValueError(cell['name']+' has no waveguides yet: wire two optical ports (teal) together.')
    o = options(rec)
    die_area(o['die_area'])
    lines = [HEADER.format(cell=cell['name']), '']
    lines += [_attrs([('wg_radius', float(o['wg_radius'])), ('die_area', str(o['die_area']).strip())]),
              f'module {rec["design"]} ();', '']
    lines += [f'  wire {w};' for w in wires]
    if wires: lines.append('')
    for d, entry in devices:
        values = parameter_values(entry, d)
        code = int(values.get('orient', 0))
        orient = ORIENTS[code] if code < len(ORIENTS) else None    # None: auto
        pairs = []
        if values.get('fixed'):     # a fixed cell left on auto keeps N
            x, y = round(float(values.get('x', 0)), 3), round(float(values.get('y', 0)), 3)
            pairs.append(('fixed', f'{_fmt(x)},{_fmt(y)},{orient or "N"}'))
        elif orient:                # explicit, even N: the automatic choice must not change it
            pairs.append(('orient', orient))
        if values.get('loss'): pairs.append(('loss', float(values['loss'])))
        attr = _attrs(pairs)
        if attr: lines.append('  '+attr)
        ports = [p['name'] for p in entry['photonic']['ports'] if p.get('port_type', OPTICAL) == OPTICAL]
        if not ports:
            lines.append(f'  {entry["model"]} {names[d["id"]]} ();')
        else:
            body = ',\n'.join(f'      .{p}({net_of.get((d["id"], p), "")})' for p in ports)
            lines += [f'  {entry["model"]} {names[d["id"]]} (', body, '  );']
        lines.append('')
    lines.append('endmodule')
    return '\n'.join(lines)+'\n'


def verilog_source(project, cell, rec=None):
    """(Verilog text, error): generated from the schematic, or the stored text, per the cell's source."""
    rec = rec or cell_record(project, cell)
    if design_source(project, cell, rec) == 'schematic':
        try: return schematic_verilog(project, cell, rec), ''
        except ValueError as exc: return '', str(exc)
    return rec['sources']['verilog'], ''


def library_folder(project, rec, option, base=None):
    """A cell library folder ('lefdef': ports.json, 'cells': GDS): the cell's option, else the linked PDK's."""
    from .cornerstone import is_photonic, package_path
    o = options(rec); tech = project.get('pdk', {})
    if o[option]: return resolve(o[option], base)
    info = tech.get('photonic', {}) if is_photonic(tech) else {}
    return package_path(tech, info.get({'lefdef': 'lefdef', 'cells': 'gds'}[option], ''))


def library(project, rec, base=None):
    """(ports.json folder, GDS folder) for a cell."""
    return library_folder(project, rec, 'lefdef', base), library_folder(project, rec, 'cells', base)


def library_label(project, rec):
    o = options(rec); tech = project.get('pdk', {})
    if o['lefdef']: return o['lefdef']
    return 'project PDK · '+tech['name'] if 'photonic' in tech else ''


# ---------------------------------------------------------------- validation

def parse_picplace(text):
    try:
        config = json.loads(text)
    except ValueError as exc:
        raise ValueError(f'The placer config is not valid JSON: {exc}') from None
    if not isinstance(config, dict):
        raise ValueError('The placer config must be a JSON object.')
    return config


def validate_record(rec):
    if not isinstance(rec, dict) or rec.get('version') != VERSION:
        raise ValueError('Unsupported photonic cell format; expected version 1.')
    if not isinstance(rec.get('design'), str) or not IDENT.fullmatch(rec['design']) or len(rec['design']) > 64:
        raise ValueError('The photonic design name must be a Verilog identifier.')
    if 'source' in rec and rec['source'] not in DESIGN_SOURCES:
        raise ValueError('The photonic design source must be "schematic" or "verilog".')
    sources = rec.get('sources')
    if not isinstance(sources, dict) or set(sources) != set(SOURCES):
        raise ValueError('A photonic cell needs Verilog, netlist and placer config sources.')
    total = 0
    for key in SOURCES:
        text = sources[key]
        if not isinstance(text, str) or '\0' in text:
            raise ValueError('Photonic sources must be text without NUL bytes.')
        total += len(text.encode('utf-8'))
    if total > MAX_SOURCE_BYTES:
        raise ValueError('Embedded photonic sources exceed the 16 MiB limit.')
    if sources['picplace']:
        parse_picplace(sources['picplace'])
    if rec.get('netlist_from') is not None and not (isinstance(rec['netlist_from'], str) and HASH.fullmatch(rec['netlist_from'])):
        raise ValueError('Invalid photonic netlist provenance.')
    opts = rec.get('options', {})
    if not isinstance(opts, dict) or set(opts) - set(OPTION_DEFAULTS):
        raise ValueError('Unknown photonic cell option.')
    for key, value in opts.items():
        if key in TEXT_OPTIONS:
            if not isinstance(value, str) or len(value) > 1024 or '\0' in value:
                raise ValueError(f'Photonic option {key} must be short text.')
        elif key in BOOL_OPTIONS:
            if type(value) is not bool:
                raise ValueError(f'Photonic option {key} must be true or false.')
        elif not (value is None and key == 'halo'):
            if type(value) not in (int, float) or not 0 <= value <= 1e6:
                raise ValueError(f'Photonic option {key} must be a non-negative number.')
    return rec


def validate_views(views):
    if not isinstance(views, dict) or set(views) - set(VIEWS):
        raise ValueError('Invalid photonic cell views.')
    for view in views.values():
        if (not isinstance(view, dict) or not isinstance(view.get('input_hash'), str)
                or not HASH.fullmatch(view['input_hash']) or not isinstance(view.get('directory'), str)):
            raise ValueError('Invalid photonic cell view record.')
        for key in ('metrics', 'summary'):
            if key in view and not isinstance(view[key], dict):
                raise ValueError('Invalid photonic cell view record.')


def validate_project(project):
    if 'photonic_pdk' in project:
        raise ValueError('This project embeds a photonic PDK from a development build. Link the CORNERSTONE '
                         'PDK through Project settings → Switch project PDK instead.')
    for cell in project['cells']:
        if 'photonic' in cell:
            try:
                validate_record(cell['photonic'])
                die_area(options(cell['photonic'])['die_area'])
            except ValueError as exc:
                raise ValueError(cell['name']+': '+str(exc)) from None
            if 'diagram' in cell['photonic']:
                raise ValueError(cell['name']+': photonic diagrams were replaced by the schematic.')
        if 'photonic_views' in cell:
            if 'photonic' not in cell:
                raise ValueError(cell['name']+': photonic views need a photonic design.')
            validate_views(cell['photonic_views'])


# ---------------------------------------------------------------- run folders and states

def workdir(jobs_dir, project_id, cid):
    return Path(jobs_dir)/project_id/'photonics'/cid


def gp_file(folder):
    place = Path(folder)/'place'
    found = sorted(place.glob('*.gp.yml')) if place.is_dir() else []
    return found[0] if found else None


def file_hash(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''): h.update(block)
    return h.hexdigest()


def place_hash(rec):
    """Everything placement reads: netlist, placer config (as parsed JSON) and overrides."""
    try:
        picplace = parse_picplace(rec['sources']['picplace']) if rec['sources']['picplace'] else None
    except ValueError:
        picplace = rec['sources']['picplace']
    return digest(dict(design=rec['design'], netlist=rec['sources']['netlist'], picplace=picplace,
                       args=options(rec)['place_args']))


def route_hash(project, rec, folder):
    """Everything routing reads: the placement on disk, the cell layouts and the router options."""
    gp = gp_file(folder)
    if gp is None: return None
    o = options(rec); tech = project.get('pdk', {})
    # The linked package's identity, not its folder on this computer.
    cells = o['cells'] or (tech.get('package_lock', {}).get('id', '')+'@'+tech.get('package_lock', {}).get('revision', '')
                           if 'photonic' in tech else '')
    return digest(dict(placement=file_hash(gp), cells=cells, bend_radius=o['bend_radius'], args=o['route_args']))


def states(project, cell, folder):
    """Each step's state: inputs/place/route -> missing | ready | done | stale | failed."""
    rec = cell_record(project, cell); src = rec['sources']; views = cell.get('photonic_views', {})
    folder = Path(folder)
    verilog, _ = verilog_source(project, cell, rec)
    if not src['netlist']:
        inputs = READY if verilog.strip() else MISSING
    elif rec.get('netlist_from') and rec['netlist_from'] != text_hash(verilog):
        inputs = STALE
    else:
        inputs = DONE
    gp = gp_file(folder)
    view = views.get('Placement')
    if view and gp is not None:
        place = DONE if view['input_hash'] == place_hash(rec) else STALE
    elif gp is None and (folder/'place'/'output.log').is_file():
        place = FAILED
    else:
        place = READY if src['netlist'] and src['picplace'] else MISSING
    view = views.get('Routing'); report = folder/'route'/'route.json'
    if view and report.is_file():
        route = DONE if view['input_hash'] == route_hash(project, rec, folder) else STALE
        try:
            if json.loads(report.read_text(encoding='utf-8')).get('status') in ('crash', 'timeout'): route = FAILED
        except ValueError:
            route = FAILED
    elif (folder/'route').is_dir() and any((folder/'route').iterdir()) and not view:
        route = FAILED
    else:
        route = READY if gp is not None else MISSING
    return dict(inputs=inputs, place=place, route=route)


def is_absolute(text):
    """Host-absolute, WSL-absolute (/home/...) or home-relative (~/...) paths."""
    return Path(text).is_absolute() or str(text).startswith(('/', '~', '\\\\'))


VIEW_STATES = {DONE: 'Current', STALE: 'Stale', FAILED: 'Failed', READY: 'Absent', MISSING: 'Absent'}


def view_rows(project, cell, folder):
    """The photonic cell's views for the Design side: [(view, state, detail)].

    States: Current, Stale (an input changed after the run), Failed (the last run did not
    finish), Absent (never run) or Missing files (bound in the project, but its run folder is
    not on this computer).
    """
    rec, views = cell_record(project, cell), cell.get('photonic_views', {})
    st = states(project, cell, folder)
    origin = ((' · generated from the schematic' if is_schematic(project, cell) else ' · generated from Verilog')
              if rec.get('netlist_from')
              else ' · imported or written' if rec['sources']['netlist'] else '')
    rows = [('Netlist', {DONE: 'Current', STALE: 'Stale', READY: 'Not generated', MISSING: 'Absent'}[st['inputs']],
             rec['design']+'.yml'+origin if rec['sources']['netlist'] else '')]
    for name, step in (('Placement', 'place'), ('Routing', 'route')):
        state = VIEW_STATES[st[step]]
        if name in views and st[step] in (READY, MISSING):
            state = 'Missing files'
        rows.append((name, state, view_detail(name, views.get(name))))
    return rows


def view_detail(name, view):
    if not view: return ''
    if name == 'Placement':
        m = view.get('metrics', {})
        parts = [f'{m["cr"]} est. crossings' if 'cr' in m else '',
                 f'IL max {m["il"]:.3f} dB' if 'il' in m else '', f'{m["t"]:.0f} s' if 't' in m else '']
    else:
        s = view.get('summary', {})
        routed = (f'{s["num_routed"]}/{s["num_nets"]} nets routed' if 'num_routed' in s and 'num_nets' in s else '')
        if routed and 'routability' in s: routed += f' ({100*s["routability"]:.1f} %)'
        parts = [routed, f'status {s["status"]}' if 'status' in s else '']
    return ' · '.join(p for p in parts if p)


def resolve(path, base=None):
    """A cell library path: absolute, or relative to the saved project's folder."""
    text = str(path or '').strip()
    if not text: return ''
    if is_absolute(text): return text
    if base is None:
        raise ValueError(f'"{text}" is relative: save the project first, or use an absolute folder.')
    return str(Path(base)/text)


def materialize(rec, folder, verilog=None):
    """Write the sources for a run into <folder>/inputs; yaml_input points at the netlist there."""
    inputs = Path(folder)/'inputs'
    if inputs.exists(): shutil.rmtree(inputs)
    inputs.mkdir(parents=True)
    design, src = rec['design'], rec['sources']
    paths = dict(verilog=inputs/(design+'.v'), netlist=inputs/(design+'.yml'), picplace=inputs/'picplace.json')
    verilog = src['verilog'] if verilog is None else verilog
    if verilog: paths['verilog'].write_text(verilog, encoding='utf-8')
    if src['netlist']: paths['netlist'].write_text(src['netlist'], encoding='utf-8')
    if src['picplace']:
        config = parse_picplace(src['picplace'])
        config['yaml_input'] = [paths['netlist'].name]; config.pop('result_dir', None)
        paths['picplace'].write_text(json.dumps(config, indent=4)+'\n', encoding='utf-8')
    return paths


# ---------------------------------------------------------------- scripts

def netlist_script(settings, project, cell, folder, base=None):
    """verilog2yml for the cell; its cells come from the option folder, else the linked PDK.

    Returns (script, verilog): the Verilog it reads, whose hash marks the netlist current.
    """
    rec = cell_record(project, cell); o = options(rec)
    verilog, error = verilog_source(project, cell, rec)
    if error: raise ValueError(error)
    if not verilog.strip():
        raise ValueError('The cell has no Verilog netlist: write or import it, or switch the design source to '
                         'the schematic.')
    lefdef = library_folder(project, rec, 'lefdef', base)
    if not lefdef:
        raise ValueError('Link a photonic PDK (Project settings → Switch project PDK), or choose a cell library '
                         '(ports.json) folder.')
    paths = materialize(rec, folder, verilog)
    return flow.netlist_script(settings, paths['verilog'], lefdef, paths['netlist'], o['halo'],
                               o['port_halo'], o['cell_halo'], o['util'], o['aspect'], o['gap'],
                               o['auto_orient']), verilog


def place_script(settings, rec, folder):
    if not rec['sources']['netlist'].strip():
        raise ValueError('The cell has no Apollo netlist. Generate it from the Verilog or import one.')
    if not rec['sources']['picplace'].strip():
        raise ValueError('The cell has no placer config. Restore the default or import one.')
    paths = materialize(rec, folder)
    return flow.place_script(settings, paths['picplace'], Path(folder)/'place', options(rec)['place_args'])


def route_script(settings, project, rec, folder, base=None):
    if gp_file(folder) is None:
        raise ValueError('Run placement first: the cell has no placement.')
    o = options(rec)
    cells = library_folder(project, rec, 'cells', base)
    return flow.route_script(settings, Path(folder)/'place', Path(folder)/'route', cells,
                             o['bend_radius'] or None, o['route_args'])


def placement_view(rec, folder):
    data = flow.load_result(folder)
    return dict(input_hash=place_hash(rec), directory=str(Path(folder)/'place'),
                metrics={k: v for k, v in data['place'].items() if v is not None})


def routing_view(project, rec, folder):
    data = flow.load_result(folder); r = data['route'] or {}
    keys = ('status', 'num_nets', 'num_routed', 'routability', 'abandoned')
    return dict(input_hash=route_hash(project, rec, folder), directory=str(Path(folder)/'route'),
                summary={k: r[k] for k in keys if r.get(k) is not None})


# ---------------------------------------------------------------- import

def read_folder_project(folder):
    """An earlier standalone Photonics Design project folder -> (name, record)."""
    folder = Path(folder)
    if folder.is_file(): folder = folder.parent
    path = folder/'project.json'
    if not path.is_file():
        raise ValueError(f'{folder} has no project.json from a Photonics Design project.')
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except ValueError as exc:
        raise ValueError(f'Could not read {path}: {exc}') from None
    design = data.get('design') or slug(folder.name)
    if not IDENT.fullmatch(str(design)): design = slug(design)
    def text(name):
        p = folder/name
        return p.read_text(encoding='utf-8') if p.is_file() else ''
    opts = dict(OPTION_DEFAULTS)
    for key in OPTION_DEFAULTS:
        if key in data: opts[key] = data[key]
    for key in PATH_OPTIONS:  # relative paths meant "inside the old folder"
        if opts[key] and not is_absolute(opts[key]): opts[key] = str(folder/opts[key])
    rec = dict(version=VERSION, design=design, source='verilog',
               sources=dict(verilog=text(design+'.v'), netlist=text(design+'.yml'), picplace=text('picplace.json')),
               netlist_from=None, options=opts)
    validate_record(rec)
    return str(data.get('name') or design), rec


def import_folder_project(project, folder, jobs_dir):
    """Add a standalone project folder as a photonic cell (inside a Studio commit); returns its id.

    Its place/ and route/ folders are copied into the cell's run folder and bound as current views.
    """
    name, rec = read_folder_project(folder)
    folder = Path(folder).parent if Path(folder).is_file() else Path(folder)
    cid = new_cell(project, unique_name(project, re.sub(r'[^A-Za-z0-9_.$-]', '_', name) or rec['design']), rec=rec)
    work = workdir(jobs_dir, project['id'], cid)
    for step in ('place', 'route'):
        if (folder/step).is_dir():
            shutil.copytree(folder/step, work/step, dirs_exist_ok=True)
    cell = find_cell(project, cid)
    if gp_file(work) is not None:
        cell['photonic_views'] = {'Placement': placement_view(rec, work)}
        if (work/'route'/'route.json').is_file():
            cell['photonic_views']['Routing'] = routing_view(project, rec, work)
    return cid
