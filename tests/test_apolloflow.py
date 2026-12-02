"""ApolloFlow engine adapter: WSL path mapping, generated scripts and result parsing (no WSL needed)."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from icstudio import apolloflow as flow

LOG = """[INFO   ] DREAMPlace - HPWL 1.234E+05
[INFO   ] DREAMPlace - critical_path_insertion_loss 0.500 dB
[INFO   ] DREAMPlace - critical_path_insertion_loss 0.345 dB
[INFO   ] DREAMPlace - Estimated crossing number: 3
[INFO   ] DREAMPlace - Estimated crossing number: 0
[INFO   ] DREAMPlace - placement takes 25.821 seconds
"""
ROUTE = dict(design='ring_bank', status='ok', returncode=0, num_nets=3, num_routed=2,
             routability=2/3, abandoned=1, runtime_route_s=55.5, bend_radius=5.0,
             critical_path=dict(nets=['n_0'], wl_um=181.9, crossings=0, il_max_db=0.35),
             nets=dict(n_0=dict(wl_um=181.943, bend_deg=180.0, crossings=0, il_db=0.347, drv=0, routed=True),
                       n_1=dict(wl_um=90.0, bend_deg=90.0, crossings=1, il_db=0.2, drv=0, routed=True),
                       n_2=dict(wl_um=0, bend_deg=0, crossings=0, il_db=0, drv=2, routed=False)))


def write_placement(folder, design='ring_bank'):
    """Fake Apollo output in <folder>/place."""
    place = Path(folder)/'place'
    (place/'plot').mkdir(parents=True, exist_ok=True)
    (place/'output.log').write_text(LOG); (place/f'{design}_0.gp.yml').write_text('{}')
    for i in (0, 50, 100): (place/'plot'/f'iter{i:04d}.png').write_bytes(b'')
    return place


def write_routing(folder, report=ROUTE):
    """Fake route.py output in <folder>/route."""
    route = Path(folder)/'route'; route.mkdir(parents=True, exist_ok=True)
    (route/'route.json').write_text(json.dumps(report)); (route/'routed.gds').write_bytes(b'')
    return route


class Paths(unittest.TestCase):
    def test_to_wsl(self):
        self.assertEqual(flow.to_wsl(r'C:\Users\a b\ApolloFlow'), '/mnt/c/Users/a b/ApolloFlow')
        self.assertEqual(flow.to_wsl('D:/x/y.v'), '/mnt/d/x/y.v')
        self.assertEqual(flow.to_wsl(r'\\wsl.localhost\Ubuntu\home\me\f'), '/home/me/f')
        self.assertEqual(flow.to_wsl(r'\\wsl$\Ubuntu\opt'), '/opt')
        self.assertEqual(flow.to_wsl('/mnt/c/x'), '/mnt/c/x')
        self.assertEqual(flow.to_wsl('~/anaconda3'), '~/anaconda3')
        self.assertEqual(flow.to_wsl(r'cells\si220'), 'cells/si220')

    def test_settings_round_trip(self):
        s = flow.Settings.from_dict(dict(distro='Ubuntu', unknown='x', lidar_env=None))
        self.assertEqual(s.distro, 'Ubuntu'); self.assertEqual(s.lidar_env, 'lidar')
        self.assertEqual(flow.Settings.from_dict(s.as_dict()), s)


class Scripts(unittest.TestCase):
    def setUp(self):
        self.s = flow.Settings(root=r'C:\Work Dir\ApolloFlow', distro='Ubuntu')

    def bash_ok(self, script):
        # Bytes, not text: text mode on Windows would hand bash CRLF line endings.
        subprocess.run(['bash', '-n'], input=script.encode('utf-8'), check=True)

    def test_place_script(self):
        script = flow.place_script(self.s, r'C:\P r\ring\picplace.json', r'C:\P r\ring\place', 'target_density=0.3 "a=b c"')
        self.assertIn("cd '/mnt/c/Work Dir/ApolloFlow'", script)
        self.assertIn("export PLACE_OUT='/mnt/c/P r/ring/place'", script)
        self.assertIn("bash ./place.sh '/mnt/c/P r/ring/picplace.json' target_density=0.3 'a=b c'", script)
        self.bash_ok(script)
        with self.assertRaises(ValueError): flow.place_script(self.s, '', 'x')
        with self.assertRaises(ValueError): flow.place_script(self.s, 'p.json', 'x', '"unterminated')

    def test_route_script(self):
        script = flow.route_script(self.s, r'C:\P r\ring\place', r'C:\P r\ring\route', r'D:\cells', 10, '--set dr.x=1')
        self.assertIn("GP=$(ls '/mnt/c/P r/ring/place'/*.gp.yml", script)
        self.assertIn("rm -rf '/mnt/c/P r/ring/route'", script)
        self.assertIn('"$PY" route.py --gp "$GP" --out \'/mnt/c/P r/ring/route\' --cells /mnt/d/cells '
                      '--bend-radius 10.0 --set dr.x=1', script)
        self.bash_ok(script)
        bare = flow.route_script(self.s, 'place', 'route')
        self.assertNotIn('--cells', bare); self.assertNotIn('--bend-radius', bare)

    def test_netlist_script(self):
        script = flow.netlist_script(self.s, r'C:\Work Dir\d.v', '../cells', 'out.yml', halo=None, cell_halo=20, util=0.045)
        self.assertIn("\"$PY\" verilog2yml.py '/mnt/c/Work Dir/d.v' --lefdef ../cells --out out.yml", script)
        self.assertIn('--cell-halo 20.0 --util 0.045', script); self.assertNotIn('--halo ', script)
        self.assertIn('--halo 50.0', flow.netlist_script(self.s, 'd.v', 'c', 'o', halo=50))
        self.assertNotIn('--auto-orient', script)
        self.assertTrue(flow.netlist_script(self.s, 'd.v', 'c', 'o', auto_orient=True).endswith(' --auto-orient'))
        with self.assertRaises(ValueError): flow.netlist_script(self.s, '', 'x', 'y')
        self.bash_ok(script); self.bash_ok(flow.check_script(self.s))

    def test_conda_home_is_expanded_by_shell(self):
        script = flow.check_script(self.s)
        self.assertIn('PY="$HOME"/anaconda3/envs/lidar/bin/python', script)
        self.assertIn('PLACE_OUT', script)

    def test_shell_command(self):
        with patch.object(flow.os, 'name', 'nt'), patch.object(flow.shutil, 'which', return_value='wsl.exe'):
            argv = flow.shell_command(self.s, 'echo hi')
        self.assertEqual(argv, ['wsl.exe', '--distribution', 'Ubuntu', '--exec', 'setsid', '-w', 'bash', '-lc', 'echo hi'])
        with patch.object(flow.os, 'name', 'nt'), patch.object(flow.shutil, 'which', return_value=None):
            self.assertEqual(flow.shell_command(flow.Settings(), 'x')[:3], ['wsl.exe', '--exec', 'setsid'])
        with patch.object(flow.os, 'name', 'posix'):
            self.assertEqual(flow.shell_command(self.s, 'x'), ['setsid', '-w', 'bash', '-lc', 'x'])


class Results(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(); self.root = Path(self.folder.name)

    def tearDown(self):
        self.folder.cleanup()

    def test_load_result(self):
        write_placement(self.root); write_routing(self.root)
        data = flow.load_result(self.root)
        self.assertEqual(data['place'], dict(cr=0, il=0.345, hpwl=1.234e5, t=25.821))
        self.assertEqual(len(data['images']), 3); self.assertTrue(data['gds'].endswith('routed.gds'))
        self.assertTrue(data['gp'].endswith('ring_bank_0.gp.yml'))
        rows = flow.net_rows(data)
        self.assertEqual(len(rows), 3); self.assertEqual(rows[2], ['n_2', 'no', 0, 0, 0, 0, 2])

    def test_empty_and_broken(self):
        data = flow.load_result(self.root)
        self.assertEqual((data['place'], data['route'], data['images'], data['gds'], data['gp']), ({}, None, [], '', ''))
        route = self.root/'route'; route.mkdir(); (route/'route.json').write_text('{bad')
        self.assertTrue(flow.load_result(self.root)['route']['status'].startswith('unreadable route.json'))


if __name__ == '__main__':
    unittest.main()
