"""Photonics Design projects: one folder per design, from inputs through placement to routing.

A project folder holds everything the ApolloFlow engine reads and writes for one design::

    <project>/
      project.json     name, design, cell library folders and per-step options
      <design>.v       structural Verilog (optional; written in the Studio or imported)
      <design>.yml     Apollo netlist (generated from the Verilog by verilog2yml, or imported)
      picplace.json    Apollo placer config; yaml_input always points at <design>.yml
      cells/           cell files imported into the project (<cell>.ports.json, <cell>.gds)
      place/           Apollo placement (place.sh with PLACE_OUT)
      route/           LiDAR routing (route.py)

This module has no Qt dependency; ``apolloflow`` builds the WSL commands.
"""
import copy
import json
import re
import shutil
from dataclasses import dataclass, asdict, field, fields
from pathlib import Path

from . import apolloflow as flow

PROJECT_FILE = 'project.json'
FORMAT = 1

# Apollo's placer settings for small photonic netlists (as ApolloFlow's verilog2yml example),
# with a target density that leaves LiDAR room to route.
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
}

VERILOG_TEMPLATE = '''// {name}: structural photonic netlist for verilog2yml.
//
// One module, cells from the project's cell library (module and port names = <cell>.ports.json),
// named connections only, and point-to-point wires (a wire joins exactly two ports).
// Constraints are Verilog attributes:
//   module    (* wg_radius = 5, die_area = "0,0,1200,400" *)   die auto-sized when absent
//   instance  (* fixed = "x,y,ORIENT" *)  (* orient = "FN" *)  (* align = "left:group" *)
//             (* loss = 0.3 *)
//   wire      (* symmetry = "group" *)    exactly two wires per group

(* wg_radius = 5 *)
module {design} ();

  wire wg_in;

  // (* fixed = "0,50,FN" *)
  // grating_coupler_elliptical gc_in (.o1(wg_in), .o2());
  // mmi1x2 split (.o1(wg_in), .o2(), .o3());

endmodule
'''

# Steps and their states.
STEPS = ('inputs', 'place', 'route')
MISSING, READY, DONE, STALE, FAILED = 'missing', 'ready', 'done', 'stale', 'failed'


def slug(name):
    """A folder and Verilog module name for a project name."""
    text = re.sub(r'[^A-Za-z0-9_]+', '_', str(name).strip()).strip('_')
    if not text:
        raise ValueError('Enter a project name with at least one letter or digit.')
    return ('p_'+text if text[0].isdigit() else text)[:64]


def default_library():
    """The RTL2GDS checkout's si220 cell library, when it is next to ApolloFlow."""
    base = flow.DEFAULT_ROOT.parent/'cell_GDS_conversion'
    lefdef, cells = base/'cspdk_lefdef'/'tests'/'gds_ref_si220', base/'cspdk'/'tests'/'gds_ref_si220'
    return (str(lefdef) if lefdef.is_dir() else '', str(cells) if cells.is_dir() else '')


@dataclass
class Options:
    """Per-project options, stored in project.json."""
    name: str = ''
    design: str = ''
    lefdef: str = ''          # folder of <cell>.ports.json (relative to the project or absolute)
    cells: str = ''           # folder of <cell>.gds for the routed layout
    halo: float = None        # LEF halo in ports.json; None = infer
    port_halo: float = 0.0
    cell_halo: float = 0.0
    util: float = 0.3
    aspect: float = 3.0
    gap: float = 20.0
    place_args: str = ''
    route_args: str = ''
    bend_radius: float = 0.0  # 0 = the netlist's wg_radius
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data):
        known = {f.name for f in fields(cls)}
        values = {k: v for k, v in (data or {}).items() if k in known}
        options = cls(**values)
        options.extra = {k: v for k, v in (data or {}).items() if k not in known and k != 'format'}
        return options

    def as_dict(self):
        data = asdict(self); extra = data.pop('extra')
        return dict(format=FORMAT, **data, **extra)


class Project:
    def __init__(self, folder, options):
        self.folder = Path(folder); self.options = options

    # ---------------------------------------------------------------- create / open
    @classmethod
    def create(cls, location, name, lefdef='', cells=''):
        design = slug(name)
        folder = Path(location)/design
        if folder.exists() and any(folder.iterdir()):
            raise ValueError(f'{folder} already exists and is not empty. Choose another name or location.')
        folder.mkdir(parents=True, exist_ok=True)
        project = cls(folder, Options(name=str(name).strip(), design=design, lefdef=lefdef, cells=cells))
        project.save()
        project.write_picplace(copy.deepcopy(DEFAULT_PICPLACE))
        project.verilog.write_text(VERILOG_TEMPLATE.format(name=project.options.name, design=design), encoding='utf-8')
        return project

    @classmethod
    def open(cls, folder):
        folder = Path(folder)
        if folder.is_file() and folder.name == PROJECT_FILE:
            folder = folder.parent
        path = folder/PROJECT_FILE
        if not path.is_file():
            raise ValueError(f'{folder} is not a Photonics Design project (no {PROJECT_FILE}).')
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except ValueError as exc:
            raise ValueError(f'Could not read {path}: {exc}') from None
        options = Options.from_dict(data)
        options.design = options.design or slug(folder.name)
        options.name = options.name or folder.name
        return cls(folder, options)

    def save(self):
        (self.folder/PROJECT_FILE).write_text(json.dumps(self.options.as_dict(), indent=2)+'\n', encoding='utf-8')

    # ---------------------------------------------------------------- paths
    @property
    def name(self): return self.options.name

    @property
    def verilog(self): return self.folder/(self.options.design+'.v')

    @property
    def netlist(self): return self.folder/(self.options.design+'.yml')

    @property
    def picplace(self): return self.folder/'picplace.json'

    @property
    def cell_folder(self): return self.folder/'cells'

    @property
    def place_dir(self): return self.folder/'place'

    @property
    def route_dir(self): return self.folder/'route'

    def resolve(self, path):
        """A project option path: relative to the project folder, or absolute."""
        text = str(path or '').strip()
        if not text:
            return ''
        absolute = Path(text).is_absolute() or text.startswith(('/', '~', '\\\\'))
        return text if absolute else str(self.folder/text)

    def relative(self, path):
        """Store paths inside the project relative to it, so the folder can move."""
        text = str(path or '').strip()
        try:
            return Path(text).resolve().relative_to(self.folder.resolve()).as_posix() if text else ''
        except ValueError:
            return text

    # ---------------------------------------------------------------- inputs
    def files(self):
        """Editable input files: (key, label, path)."""
        return [('verilog', 'Verilog netlist', self.verilog),
                ('netlist', 'Apollo netlist (YAML)', self.netlist),
                ('picplace', 'Placer config', self.picplace)]

    def file(self, key):
        return dict((k, p) for k, _, p in self.files())[key]

    def import_file(self, key, source):
        """Copy an uploaded input over the project's file of that kind."""
        source, target = Path(source), self.file(key)
        if not source.is_file():
            raise ValueError(f'{source} is not a file.')
        if source.resolve() != target.resolve():
            shutil.copyfile(source, target)
        if key == 'picplace':
            self.read_picplace()  # validates, and points yaml_input at the project netlist
        return target

    def import_cells(self, sources):
        """Copy cell files (<cell>.ports.json, <cell>.gds) into cells/; set the library folders when unset."""
        self.cell_folder.mkdir(exist_ok=True)
        copied = []
        for source in map(Path, sources):
            if not source.is_file():
                raise ValueError(f'{source} is not a file.')
            shutil.copyfile(source, self.cell_folder/source.name); copied.append(source.name)
        if any(n.endswith('.ports.json') for n in copied) and not self.options.lefdef:
            self.options.lefdef = 'cells'
        if any(n.lower().endswith('.gds') for n in copied) and not self.options.cells:
            self.options.cells = 'cells'
        self.save()
        return copied

    def write_picplace(self, config):
        config['yaml_input'] = [self.netlist.name]
        config.pop('result_dir', None)  # place.sh sets it
        self.picplace.write_text(json.dumps(config, indent=4)+'\n', encoding='utf-8')

    def read_picplace(self):
        """Parse picplace.json, rewriting yaml_input to the project netlist when it points elsewhere."""
        try:
            config = json.loads(self.picplace.read_text(encoding='utf-8'))
        except FileNotFoundError:
            raise ValueError('The project has no picplace.json. Import one or restore the default.') from None
        except ValueError as exc:
            raise ValueError(f'picplace.json is not valid JSON: {exc}') from None
        if not isinstance(config, dict):
            raise ValueError('picplace.json must hold a JSON object.')
        if config.get('yaml_input') != [self.netlist.name] or 'result_dir' in config:
            self.write_picplace(config)
        return config

    def restore_picplace(self):
        self.write_picplace(copy.deepcopy(DEFAULT_PICPLACE))

    # ---------------------------------------------------------------- steps
    def gp(self):
        found = sorted(self.place_dir.glob('*.gp.yml')) if self.place_dir.is_dir() else []
        return found[0] if found else None

    def result(self):
        return flow.load_result(self.folder)

    @staticmethod
    def _mtime(path):
        try:
            return Path(path).stat().st_mtime
        except (OSError, TypeError):
            return None

    def states(self):
        """Each step's state: inputs/place/route -> missing | ready | done | stale | failed."""
        m = self._mtime
        v, y, cfg = m(self.verilog), m(self.netlist), m(self.picplace)
        if y is None:
            inputs = READY if v is not None else MISSING
        else:
            inputs = STALE if v is not None and v > y else DONE
        gp = self.gp()
        if gp is not None:
            g = m(gp)
            place = STALE if max([t for t in (y, cfg) if t is not None], default=0) > g else DONE
        elif (self.place_dir/'output.log').is_file():
            place = FAILED
        else:
            place = READY if y is not None and cfg is not None else MISSING
        report = self.route_dir/'route.json'
        if report.is_file():
            route = STALE if gp is not None and m(gp) > m(report) else DONE
            try:
                if json.loads(report.read_text(encoding='utf-8')).get('status') in ('crash', 'timeout'):
                    route = FAILED
            except ValueError:
                route = FAILED
        elif self.route_dir.is_dir() and any(self.route_dir.iterdir()):
            route = FAILED
        else:
            route = READY if gp is not None else MISSING
        return dict(inputs=inputs, place=place, route=route)

    # ---------------------------------------------------------------- scripts
    def netlist_script(self, settings):
        o = self.options
        if not self.verilog.is_file():
            raise ValueError(f'Write or import {self.verilog.name} first.')
        if not o.lefdef:
            raise ValueError('Choose the cell library (ports.json) folder, or import cell files into the project.')
        return flow.netlist_script(settings, self.verilog, self.resolve(o.lefdef), self.netlist, o.halo,
                                   o.port_halo, o.cell_halo, o.util, o.aspect, o.gap)

    def place_script(self, settings):
        if not self.netlist.is_file():
            raise ValueError(f'The project has no netlist ({self.netlist.name}). Generate it from the Verilog or import one.')
        self.read_picplace()
        return flow.place_script(settings, self.picplace, self.place_dir, self.options.place_args)

    def route_script(self, settings):
        if self.gp() is None:
            raise ValueError('Run placement first: the project has no placement.')
        o = self.options
        return flow.route_script(settings, self.place_dir, self.route_dir, self.resolve(o.cells),
                                 o.bend_radius or None, o.route_args)
