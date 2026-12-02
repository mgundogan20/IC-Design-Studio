"""Photonics Design projects: create/open, inputs, step states and the scripts each step runs."""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest

from icstudio import apolloflow as flow
from icstudio import photonics as pj
from tests.test_apolloflow import ROUTE, write_placement, write_routing


def touch_later(path, seconds=5):
    """Move a file's mtime forward, so 'changed after' checks do not depend on clock resolution."""
    t = time.time()+seconds; os.utime(path, (t, t))


class Projects(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(); self.base = Path(self.folder.name)
        self.s = flow.Settings(root=r'C:\Flow\ApolloFlow')

    def tearDown(self):
        self.folder.cleanup()

    def test_slug(self):
        self.assertEqual(pj.slug('Ring filter bank!'), 'Ring_filter_bank')
        self.assertEqual(pj.slug('8x8 mesh'), 'p_8x8_mesh')
        with self.assertRaises(ValueError): pj.slug(' -- ')

    def test_create_and_open(self):
        p = pj.Project.create(self.base, 'Ring bank', lefdef='/lib/ports', cells='cells')
        self.assertEqual(p.folder, self.base/'Ring_bank')
        self.assertTrue(p.verilog.is_file()); self.assertIn('module Ring_bank ();', p.verilog.read_text())
        self.assertFalse(p.netlist.exists())
        config = json.loads(p.picplace.read_text())
        self.assertEqual(config['yaml_input'], ['Ring_bank.yml']); self.assertNotIn('result_dir', config)
        q = pj.Project.open(p.folder/'project.json')
        self.assertEqual((q.name, q.options.design, q.options.lefdef), ('Ring bank', 'Ring_bank', '/lib/ports'))
        self.assertEqual(q.resolve('cells'), str(p.folder/'cells')); self.assertEqual(q.resolve('/lib/ports'), '/lib/ports')
        with self.assertRaises(ValueError): pj.Project.create(self.base, 'Ring bank')
        with self.assertRaises(ValueError): pj.Project.open(self.base)

    def test_unknown_keys_survive_a_save(self):
        p = pj.Project.create(self.base, 'keep')
        data = json.loads((p.folder/'project.json').read_text()); data['future'] = 1
        (p.folder/'project.json').write_text(json.dumps(data))
        q = pj.Project.open(p.folder); q.options.util = 0.2; q.save()
        data = json.loads((p.folder/'project.json').read_text())
        self.assertEqual((data['future'], data['util'], data['format']), (1, 0.2, 1))

    def test_imports(self):
        p = pj.Project.create(self.base, 'imp')
        src = self.base/'other.json'; src.write_text(json.dumps(dict(yaml_input='x.yml', result_dir='r', target_density=0.5)))
        p.import_file('picplace', src)
        config = json.loads(p.picplace.read_text())
        self.assertEqual((config['yaml_input'], config['target_density']), (['imp.yml'], 0.5)); self.assertNotIn('result_dir', config)
        (self.base/'n.yml').write_text('instances: {}\n'); p.import_file('netlist', self.base/'n.yml')
        self.assertEqual(p.netlist.read_text(), 'instances: {}\n')
        (self.base/'mmi.ports.json').write_text('{}'); (self.base/'mmi.gds').write_bytes(b'')
        self.assertEqual(p.import_cells([self.base/'mmi.ports.json', self.base/'mmi.gds']), ['mmi.ports.json', 'mmi.gds'])
        self.assertTrue((p.cell_folder/'mmi.gds').is_file())
        self.assertEqual((p.options.lefdef, p.options.cells), ('cells', 'cells'))
        (self.base/'bad.json').write_text('[1]')
        with self.assertRaises(ValueError): p.import_file('picplace', self.base/'bad.json')
        with self.assertRaises(ValueError): p.import_file('netlist', self.base/'missing.yml')

    def test_states(self):
        p = pj.Project.create(self.base, 'flow')
        self.assertEqual(p.states(), dict(inputs='ready', place='missing', route='missing'))
        p.verilog.unlink()
        self.assertEqual(p.states()['inputs'], 'missing')
        p.netlist.write_text('{}')
        self.assertEqual(p.states(), dict(inputs='done', place='ready', route='missing'))
        p.verilog.write_text('module flow (); endmodule'); touch_later(p.verilog)
        self.assertEqual(p.states()['inputs'], 'stale')
        p.netlist.write_text('{}'); touch_later(p.netlist, 10)
        (p.place_dir).mkdir(); (p.place_dir/'output.log').write_text('error')
        self.assertEqual(p.states()['place'], 'failed')
        gp = write_placement(p.folder, 'flow')/'flow_0.gp.yml'; touch_later(gp, 20)
        self.assertEqual(p.states(), dict(inputs='done', place='done', route='ready'))
        report = write_routing(p.folder)/'route.json'; touch_later(report, 30)
        self.assertEqual(p.states()['route'], 'done')
        touch_later(gp, 40)
        self.assertEqual(p.states()['route'], 'stale')
        touch_later(p.picplace, 50)
        self.assertEqual(p.states()['place'], 'stale')
        write_routing(p.folder, dict(ROUTE, status='crash'))
        self.assertEqual(p.states()['route'], 'failed')

    def test_scripts(self):
        p = pj.Project.create(self.base, 'run', lefdef='cells', cells='/lib/gds')
        p.options.place_args = 'target_density=0.25'; p.options.bend_radius = 10
        script = p.netlist_script(self.s)
        self.assertIn('verilog2yml.py '+flow._q(p.verilog)+' --lefdef '+flow._q(p.folder/'cells')+' --out '+flow._q(p.netlist), script)
        with self.assertRaises(ValueError): p.place_script(self.s)   # no netlist yet
        p.netlist.write_text('{}')
        p.picplace.write_text(json.dumps(dict(yaml_input=['elsewhere.yml'])))
        script = p.place_script(self.s)
        self.assertIn('PLACE_OUT='+flow._q(p.place_dir), script); self.assertIn('target_density=0.25', script)
        self.assertEqual(json.loads(p.picplace.read_text())['yaml_input'], ['run.yml'])
        with self.assertRaises(ValueError): p.route_script(self.s)   # no placement yet
        write_placement(p.folder, 'run')
        script = p.route_script(self.s)
        self.assertIn('--cells /lib/gds --bend-radius 10.0', script); self.assertIn('--out '+flow._q(p.route_dir), script)
        p.options.lefdef = ''
        with self.assertRaises(ValueError): p.netlist_script(self.s)


if __name__ == '__main__':
    unittest.main()
