"""ApolloFlow engine adapter: WSL commands for photonic netlist, placement and routing, and result parsing.

ApolloFlow (verilog2yml + Apollo placement + LiDAR routing) is a set of scripts that run inside
WSL. This module has no Qt dependency: it turns settings and a project's paths into an argv for
``wsl.exe`` (or ``bash`` on Linux) and parses a project's ``place/`` and ``route/`` folders,
which are read directly from the host file system, so only the commands cross into WSL.
"""
import json
import os
import re
import shlex
import shutil
from dataclasses import dataclass, asdict
from pathlib import Path, PureWindowsPath

DEFAULT_ROOT = Path(__file__).resolve().parents[2]/'ApolloFlow'


@dataclass
class Settings:
    root: str = str(DEFAULT_ROOT)
    distro: str = ''
    conda: str = '~/anaconda3'
    apollo_env: str = 'apollo'
    lidar_env: str = 'lidar'

    @classmethod
    def from_dict(cls, data):
        known = cls.__dataclass_fields__
        return cls(**{k: str(v) for k, v in (data or {}).items() if k in known and v is not None})

    def as_dict(self):
        return asdict(self)


def to_wsl(path):
    """Host path -> path inside WSL. ``C:\\a\\b`` -> ``/mnt/c/a/b``; ``\\\\wsl.localhost\\D\\x`` -> ``/x``."""
    text = str(path).strip()
    if not text or text.startswith(('/', '~')):
        return text
    match = re.match(r'^[\\/]{2}(?:wsl\.localhost|wsl\$)[\\/][^\\/]+(.*)$', text, re.I)
    if match:
        return '/'+'/'.join(p for p in re.split(r'[\\/]', match.group(1)) if p)
    win = PureWindowsPath(text)
    if win.drive and len(win.drive) == 2 and win.drive[1] == ':':
        return '/mnt/'+win.drive[0].lower()+''.join('/'+p for p in win.parts[1:])
    return text.replace('\\', '/')


def _q(path):
    """Quote a WSL path, leaving a leading ``~/`` for the shell to expand."""
    text = to_wsl(path)
    if text == '~' or text.startswith('~/'):
        return '"$HOME"'+shlex.quote(text[1:]) if len(text) > 1 else '"$HOME"'
    return shlex.quote(text)


def _prelude(settings):
    return '\n'.join([
        'set -uo pipefail',
        'cd '+_q(settings.root)+' || exit 1',
        'export APOLLO_ENV='+shlex.quote(settings.apollo_env)+' LIDAR_ENV='+shlex.quote(settings.lidar_env),
        'PY='+_q(settings.conda.rstrip('/')+'/envs/'+settings.lidar_env+'/bin/python'),
    ])


def shell_command(settings, script):
    """argv that runs a bash script inside WSL on Windows, or directly with bash elsewhere.

    ``setsid -w`` gives the script its own process group, so stopping a job can signal Apollo
    and LiDAR without reaching the Studio process, and still waits for the script to exit.
    """
    command = ['setsid', '-w', 'bash', '-lc', script]
    if os.name == 'nt':
        wsl = shutil.which('wsl.exe') or 'wsl.exe'
        return [wsl, *(['--distribution', settings.distro] if settings.distro.strip() else []),
                '--exec', *command]
    return command


def check_script(settings):
    return _prelude(settings)+'\n'+'\n'.join([
        'echo "ApolloFlow: $(pwd)"',
        'for f in place.sh route.py verilog2yml.py; do [ -f "$f" ] || { echo "missing $f"; exit 1; }; done',
        'grep -q PLACE_OUT place.sh || { echo "place.sh is too old: it does not support PLACE_OUT"; exit 1; }',
        '[ -x "$PY" ] && echo "LiDAR python: $PY ($("$PY" --version 2>&1))" || { echo "missing $PY"; exit 1; }',
        'CONDA='+_q(settings.conda.rstrip('/')+'/bin/conda'),
        '"$CONDA" env list || exit 1',
        'command -v nvidia-smi >/dev/null && nvidia-smi --query-gpu=name,memory.total --format=csv,noheader || echo "no GPU visible (placement needs CUDA)"',
        'echo "WSL check passed."',
    ])


def _split(text):
    try:
        return shlex.split(text or '')
    except ValueError as exc:
        raise ValueError(f'Could not parse arguments {text!r}: {exc}') from None


def netlist_script(settings, verilog, lefdef, out, halo=None, port_halo=0.0, cell_halo=0.0,
                   util=0.3, aspect=3.0, gap=20.0, auto_orient=False):
    if not str(verilog).strip() or not str(lefdef).strip() or not str(out).strip():
        raise ValueError('Choose the Verilog file, the cell library (ports.json) folder and the output YAML.')
    args = ['verilog2yml.py', _q(verilog), '--lefdef', _q(lefdef), '--out', _q(out)]
    if halo is not None:
        args += ['--halo', repr(float(halo))]
    args += ['--port-halo', repr(float(port_halo)), '--cell-halo', repr(float(cell_halo)),
             '--util', repr(float(util)), '--aspect', repr(float(aspect)), '--gap', repr(float(gap))]
    if auto_orient:
        args.append('--auto-orient')  # Apollo keeps the orientation it is given
    return _prelude(settings)+'\n"$PY" '+' '.join(args)


def place_script(settings, picplace, out_dir, place_args=''):
    """Place one project: ``place.sh <picplace.json> [key=value...]`` writing into ``out_dir``."""
    if not str(picplace).strip() or not str(out_dir).strip():
        raise ValueError('The project has no placer config or placement folder.')
    args = [shlex.quote(a) for a in _split(place_args)]
    return _prelude(settings)+'\n'+'\n'.join([
        'export PLACE_OUT='+_q(out_dir),
        ' '.join(['bash ./place.sh', _q(picplace), *args]),
    ])


def route_script(settings, place_dir, out_dir, cells='', bend_radius=None, route_args=''):
    """Route the placement in ``place_dir`` with LiDAR (route.py) into a fresh ``out_dir``."""
    args = ['--out', _q(out_dir)]
    if str(cells or '').strip():
        args += ['--cells', _q(cells)]
    if bend_radius:
        args += ['--bend-radius', repr(float(bend_radius))]
    args += [shlex.quote(a) for a in _split(route_args)]
    return _prelude(settings)+'\n'+'\n'.join([
        'GP=$(ls '+_q(place_dir)+'/*.gp.yml 2>/dev/null | head -1)',
        '[ -n "$GP" ] || { echo "No placement (*.gp.yml) found; run placement first."; exit 1; }',
        'rm -rf '+_q(out_dir),
        '"$PY" route.py --gp "$GP" '+' '.join(args),
    ])


# ---------------------------------------------------------------- results

def _last(pattern, text, cast=float):
    found = re.findall(pattern, text)
    try:
        return cast(found[-1]) if found else None
    except ValueError:
        return None


def place_metrics(place_dir):
    """Estimated crossings, critical-path IL, HPWL and runtime from Apollo's log (as summarize.py)."""
    log = Path(place_dir)/'output.log'
    if not log.is_file():
        return {}
    text = log.read_text(encoding='utf-8', errors='replace')
    return dict(cr=_last(r'Estimated crossing number: (\d+)', text, int),
                il=_last(r'critical_path_insertion_loss ([\d.]+) dB', text),
                hpwl=_last(r'HPWL ([\d.E+-]+)', text),
                t=_last(r'placement takes ([\d.]+) seconds', text))


def load_result(directory):
    """A folder's ``place/`` and ``route/`` results (a project folder has both)."""
    directory = Path(directory)
    place, route = directory/'place', directory/'route'
    data = dict(key=directory.name, path=str(directory), place=place_metrics(place), route=None,
                images=sorted(str(p) for p in (place/'plot').glob('iter*.png')) if (place/'plot').is_dir() else [],
                gds=str(route/'routed.gds') if (route/'routed.gds').is_file() else '',
                gp=next((str(p) for p in sorted(place.glob('*.gp.yml'))), '') if place.is_dir() else '')
    report = route/'route.json'
    if report.is_file():
        try:
            data['route'] = json.loads(report.read_text(encoding='utf-8'))
        except ValueError as exc:
            data['route'] = dict(status='unreadable route.json: '+str(exc))
    return data


NET_COLUMNS = ['Net', 'Routed', 'WL (µm)', 'Bends (°)', 'Crossings', 'IL (dB)', 'DRV']


def net_rows(data):
    nets = (data.get('route') or {}).get('nets') or {}
    rows = []
    for name, n in nets.items():
        rows.append([name, 'yes' if n.get('routed') else 'no', n.get('wl_um'), n.get('bend_deg'),
                     n.get('crossings'), n.get('il_db'), n.get('drv')])
    return rows


def render_gds(gds, png, width=1600, height=1000):
    """Render a GDS to PNG with the bundled KLayout (same engine as the Design workspace)."""
    from klayout import lay
    view = lay.LayoutView()
    view.load_layout(str(gds), True)
    view.max_hier()
    view.zoom_fit()
    view.save_image(str(png), width, height)
    return str(png)
