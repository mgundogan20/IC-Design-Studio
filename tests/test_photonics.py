"""Photonic cells in a Studio project: schematic netlists, records, validation, step states, run inputs, import."""
import json
from pathlib import Path
import tempfile
import unittest

from icstudio import apolloflow as flow
from icstudio import photonics as pj
from icstudio.model import clone, example, save_project, load_project, validate
from tests.test_apolloflow import ROUTE, write_placement, write_routing
from tests.test_cornerstone import linked_project, place

VERILOG = 'module flow (); endmodule\n'


def project_with_cell(name='ring_bank', verilog=VERILOG):
    """A Verilog photonic cell (no schematic devices) in a generic project."""
    p = example('empty'); cid = pj.new_cell(p, name, pj.default_record(pj.slug(name), verilog)); validate(p)
    return p, cid


def connect(cell, *ends, net):
    """Legacy (wire-less) cells take their connectivity from the device nets directly."""
    devices = {d['name']: d for d in cell['devices']}
    for name, pin in ends: devices[name]['nets'][pin] = net


def splitter_schematic(folder):
    """gc_in -> mmi1x2 -> two couplers, drawn in the top cell's schematic."""
    p, _ = linked_project(folder)
    cell = p['cells'][0]
    place(p, cell, 'gc', 'gc_in', fixed='yes', x='0', y='50', orient='FN')
    place(p, cell, 'mmi1x2', 'split', (200, 0))
    place(p, cell, 'gc', 'gc_a', (400, -100), orient='FN')
    place(p, cell, 'gc', 'gc_b', (400, 100), loss='0.3')
    connect(cell, ('gc_in', 'o1'), ('split', 'o1'), net='in')
    connect(cell, ('split', 'o2'), ('gc_a', 'o1'), net='a')
    connect(cell, ('split', 'o3'), ('gc_b', 'o1'), net='b')
    return validate(p), cell['id']


class Schematic(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.p, self.cid = splitter_schematic(self.folder.name)
        self.cell = pj.find_cell(self.p, self.cid)

    def tearDown(self):
        self.folder.cleanup()

    def test_cell_is_photonic(self):
        self.assertEqual([c['id'] for c in pj.photonic_cells(self.p)], [self.cid])
        self.assertTrue(pj.is_schematic(self.p, self.cell))
        self.assertNotIn('photonic', self.cell)                      # no record until an edit or a run
        rec = pj.cell_record(self.p, self.cell)
        self.assertEqual((rec['design'], rec['sources']['verilog']), ('top', ''))
        self.assertIs(pj.record(self.p, self.cid), self.cell['photonic'])   # created inside an edit
        validate(self.p)
        from icstudio.design_automation import inspect
        self.assertEqual({c['id']: c['views'] for c in inspect(self.p)['cells']}[self.cid], ['schematic', 'photonic'])
        generic = example('empty')                                   # no photonic PDK: nothing photonic
        self.assertEqual(pj.photonic_cells(generic), [])

    def test_verilog(self):
        text = pj.schematic_verilog(self.p, self.cell)
        self.assertEqual(text, '\n'.join([
            pj.HEADER.format(cell='top'), '',
            '(* wg_radius = 5 *)', 'module top ();', '',
            '  wire in;', '  wire a;', '  wire b;', '',
            '  (* fixed = "0,50,FN" *)', '  gc gc_in (', '      .o1(in)', '  );', '',
            '  mmi1x2 split (', '      .o1(in),', '      .o2(a),', '      .o3(b)', '  );', '',
            '  (* orient = "FN" *)', '  gc gc_a (', '      .o1(a)', '  );', '',
            '  (* loss = 0.3 *)', '  gc gc_b (', '      .o1(b)', '  );', '',
            'endmodule', '']))
        # orient: "auto" (the default) writes nothing and lets verilog2yml choose; an explicit
        # orientation, even N, is written so the automatic choice leaves it alone. A fixed cell
        # left on auto is fixed in N.
        devices = {d['name']: d for d in self.cell['devices']}
        devices['split']['model_params']['orient'] = 'N'
        devices['gc_in']['model_params']['orient'] = 'auto'
        text = pj.schematic_verilog(self.p, self.cell)
        self.assertIn('  (* orient = "N" *)\n  mmi1x2 split (', text)
        self.assertIn('  (* fixed = "0,50,N" *)\n  gc gc_in (', text)
        rec = pj.record(self.p, self.cid)
        rec['options'].update(wg_radius=10.0, die_area='0,0,500,200')
        self.assertIn('(* wg_radius = 10, die_area = "0,0,500,200" *)', pj.schematic_verilog(self.p, self.cell))

    def test_open_ports_names_and_electrical_pins(self):
        cell = self.cell
        connect(cell, ('gc_b', 'o1'), net='open')                    # split.o3 now alone: an open port
        place(self.p, cell, 'heater', 'module', (0, 300))            # a Verilog keyword as a name
        connect(cell, ('module', 'e1'), ('module', 'e2'), net='bias')    # electrical: not optical
        from icstudio.model import device
        r = device('R', 'R1', 0, 500); r['nets'] = {'p': 'bias', 'n': '0'}; cell['devices'].append(r)
        validate(self.p)
        text = pj.schematic_verilog(self.p, cell)
        self.assertIn('      .o3()', text); self.assertIn('      .o1()', text)
        self.assertIn('  heater u_module (', text)
        self.assertNotIn('bias', text); self.assertNotIn('R1', text)
        self.assertNotIn('.o2(', text.split('gc gc_in (')[1].split(');')[0])   # fibre port not listed

    def test_errors_name_the_net(self):
        cell = self.cell
        connect(cell, ('gc_b', 'o1'), net='a')                       # three optical ports on one net
        validate(self.p)
        with self.assertRaisesRegex(ValueError, r'Net a joins 3 optical ports \(.*\): a waveguide joins exactly two'):
            pj.schematic_verilog(self.p, cell)
        connect(cell, ('gc_b', 'o1'), net='b'); connect(cell, ('gc_a', 'o2'), net='a')   # optical to fibre port
        with self.assertRaisesRegex(ValueError, r'Net a joins an optical port to gc_a.o2'):
            pj.schematic_verilog(self.p, cell)
        self.assertEqual(pj.states(self.p, cell, Path(self.folder.name)/'w')['inputs'], 'missing')
        self.assertIn('gc_a.o2', pj.verilog_source(self.p, cell)[1])
        rec = pj.record(self.p, self.cid); connect(cell, ('gc_a', 'o2'), net='fibre')
        rec['options']['die_area'] = '1,2'
        with self.assertRaises(ValueError): validate(self.p)

    def test_a_circuit_needs_waveguides(self):
        for d in self.cell['devices']:
            for pin in d['nets']: d['nets'][pin] = 'open_'+d['name']+'_'+pin
        with self.assertRaisesRegex(ValueError, 'no waveguides yet'): pj.schematic_verilog(self.p, self.cell)
        self.assertEqual(pj.states(self.p, self.cell, Path(self.folder.name)/'w')['inputs'], 'missing')

    def test_states_follow_the_schematic(self):
        work = Path(self.folder.name)/'work'
        self.assertEqual(pj.states(self.p, self.cell, work), dict(inputs='ready', place='missing', route='missing'))
        rec = pj.record(self.p, self.cid)
        rec['sources']['netlist'] = 'instances: {}\n'
        rec['netlist_from'] = pj.text_hash(pj.schematic_verilog(self.p, self.cell))
        self.assertEqual(pj.states(self.p, self.cell, work)['inputs'], 'done')
        self.cell['devices'][1]['model_params']['orient'] = 'S'      # a schematic edit
        self.assertEqual(pj.states(self.p, self.cell, work)['inputs'], 'stale')

    def test_library_and_scripts_use_the_linked_pdk(self):
        s = flow.Settings(root=r'C:\Flow\ApolloFlow'); work = Path(self.folder.name)/'work'
        rec = pj.cell_record(self.p, self.cell)
        lefdef, gds = pj.library(self.p, rec)
        root = Path(self.p['pdk']['package_root'])
        self.assertEqual((lefdef, gds), (str(root/'cspdk_lefdef/tests/gds_ref_si220'), str(root/'cspdk/tests/gds_ref_si220')))
        self.assertEqual(pj.library_label(self.p, rec), 'project PDK · '+self.p['pdk']['name'])
        script, verilog = pj.netlist_script(s, self.p, self.cell, work)
        self.assertEqual((work/'inputs'/'top.v').read_text(), verilog)
        self.assertIn('--lefdef '+flow._q(lefdef), script)
        self.assertTrue(script.endswith(' --auto-orient'))            # on by default
        pj.record(self.p, self.cid)['options']['auto_orient'] = False
        self.assertNotIn('--auto-orient', pj.netlist_script(s, self.p, self.cell, work)[0])
        write_placement(work, 'top')
        self.assertIn('--cells '+flow._q(gds), pj.route_script(s, self.p, rec, work))
        rec = pj.record(self.p, self.cid); rec['options'].update(lefdef='/other/ports', cells='/other/gds')
        self.assertEqual(pj.library(self.p, rec), ('/other/ports', '/other/gds'))

    def test_route_hash_is_independent_of_the_package_folder(self):
        work = Path(self.folder.name)/'work'; write_placement(work, 'top')
        rec = pj.record(self.p, self.cid)
        before = pj.route_hash(self.p, rec, work)
        q = clone(self.p); q['pdk']['package_root'] = r'D:\moved'
        self.assertEqual(pj.route_hash(q, rec, work), before)

    def test_view_rows(self):
        work = Path(self.folder.name)/'work'
        rec = pj.record(self.p, self.cid)
        rec['sources']['netlist'] = '{}'; rec['netlist_from'] = pj.text_hash(pj.schematic_verilog(self.p, self.cell))
        self.assertEqual(pj.view_rows(self.p, self.cell, work)[0], ('Netlist', 'Current', 'top.yml · generated from the schematic'))

    def test_switch_between_schematic_and_verilog(self):
        work = Path(self.folder.name)/'work'
        drawn = pj.schematic_verilog(self.p, self.cell)
        self.assertEqual(pj.design_source(self.p, self.cell), 'schematic')
        # The first switch starts the Verilog from the schematic; from then on the two are separate.
        rec = pj.set_source(self.p, self.cid, 'verilog'); validate(self.p)
        self.assertEqual(rec['source'], 'verilog'); self.assertFalse(pj.is_schematic(self.p, self.cell))
        self.assertNotIn(pj.HEADER.format(cell='top'), rec['sources']['verilog'])
        self.assertIn('Started from the schematic of top', rec['sources']['verilog'])
        self.assertEqual(rec['sources']['verilog'].splitlines()[1:], drawn.splitlines()[1:])
        written = 'module top ();\n  wire x;\n  gc g1 (.o1(x));\n  gc g2 (.o1(x));\nendmodule\n'
        rec['sources']['verilog'] = written
        self.assertEqual(pj.verilog_source(self.p, self.cell), (written, ''))
        self.assertEqual(pj.netlist_script(flow.Settings(root='/f'), self.p, self.cell, work)[1], written)
        self.assertEqual((work/'inputs'/'top.v').read_text(), written)
        self.assertEqual(pj.view_rows(self.p, self.cell, work)[0][1], 'Not generated')
        rec['sources']['netlist'] = '{}'; rec['netlist_from'] = pj.text_hash(written)
        self.assertEqual(pj.states(self.p, self.cell, work)['inputs'], 'done')
        self.assertEqual(pj.view_rows(self.p, self.cell, work)[0][2], 'top.yml · generated from Verilog')
        self.cell['devices'][1]['model_params']['orient'] = 'S'      # schematic edits do not affect it
        self.assertEqual(pj.states(self.p, self.cell, work)['inputs'], 'done')
        self.assertEqual([c['id'] for c in pj.photonic_cells(self.p)], [self.cid])
        # Back to the schematic: its netlist is used again, the Verilog is kept, and the netlist is stale.
        pj.set_source(self.p, self.cid, 'schematic')
        self.assertTrue(pj.is_schematic(self.p, self.cell))
        self.assertEqual(rec['sources']['verilog'], written)
        self.assertEqual(pj.verilog_source(self.p, self.cell)[0], pj.schematic_verilog(self.p, self.cell))
        self.assertEqual(pj.states(self.p, self.cell, work)['inputs'], 'stale')
        pj.set_source(self.p, self.cid, 'verilog')                    # a second switch keeps the written text
        self.assertEqual(rec['sources']['verilog'], written)
        self.assertEqual(pj.states(self.p, self.cell, work)['inputs'], 'done')
        with self.assertRaises(ValueError): pj.set_source(self.p, self.cid, 'layout')
        q = clone(self.p); pj.record(q, self.cid)['source'] = 'layout'
        with self.assertRaisesRegex(ValueError, 'design source'): validate(q)

    def test_verilog_cell_can_switch_to_a_drawn_schematic(self):
        p, cid = project_with_cell()
        cell = pj.find_cell(p, cid)
        self.assertEqual(cell['photonic']['source'], 'verilog')
        pj.set_source(p, cid, 'schematic')                            # nothing drawn yet
        self.assertEqual(cell['photonic']['sources']['verilog'], VERILOG)
        self.assertEqual(pj.states(p, cell, Path(self.folder.name)/'w')['inputs'], 'missing')
        self.assertIn('no photonic devices', pj.verilog_source(p, cell)[1])
        legacy = {k: v for k, v in pj.record(self.p, self.cid).items() if k != 'source'}
        self.cell['photonic'] = legacy                                # records saved before 'source'
        self.assertEqual(pj.design_source(self.p, self.cell), 'schematic'); validate(self.p)

    def test_old_development_formats_are_refused(self):
        q = clone(self.p); q['photonic_pdk'] = {}
        with self.assertRaisesRegex(ValueError, 'Switch project PDK'): validate(q)
        q = clone(self.p); pj.record(q, self.cid)['diagram'] = {}
        with self.assertRaisesRegex(ValueError, 'replaced by the schematic'): validate(q)


class Records(unittest.TestCase):
    def test_slug(self):
        self.assertEqual(pj.slug('Ring filter bank!'), 'Ring_filter_bank')
        self.assertEqual(pj.slug('8x8 mesh'), 'p_8x8_mesh')
        with self.assertRaises(ValueError): pj.slug(' -- ')

    def test_new_cell(self):
        p, cid = project_with_cell('ring-bank.v2')
        cell = pj.find_cell(p, cid)
        self.assertEqual((cell['ports'], cell['devices'], cell['shapes']), ([], [], []))
        rec = cell['photonic']
        self.assertEqual(rec['design'], 'ring_bank_v2')
        self.assertEqual(rec['sources']['verilog'], VERILOG)
        self.assertEqual(rec['sources']['netlist'], '')
        self.assertEqual(json.loads(rec['sources']['picplace'])['target_density'], 0.3)
        self.assertEqual(json.loads(rec['sources']['picplace'])['orient_opt_flag'], 1)   # ApolloFlow/apollo_patch
        self.assertEqual(pj.options(rec)['lefdef'], '')
        self.assertEqual([c['id'] for c in pj.photonic_cells(p)], [cid])
        self.assertFalse(pj.is_schematic(p, cell))
        with self.assertRaises(ValueError): pj.new_cell(p, 'RING-BANK.v2', rec)   # names are unique, case-insensitive
        with self.assertRaises(ValueError): pj.new_cell(p, '9 bad', rec)
        self.assertEqual(pj.unique_name(p, 'ring-bank.v2'), 'ring-bank.v2_2')

    def test_saved_with_the_project(self):
        p, cid = project_with_cell()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'mixed.icproj'; save_project(p, path)
            q = load_project(path)
        self.assertEqual(pj.find_cell(q, cid)['photonic'], pj.find_cell(p, cid)['photonic'])

    def test_validation(self):
        p, cid = project_with_cell()
        def broken(change):
            q = clone(p); change(pj.find_cell(q, cid)); return q
        for change in (lambda c: c['photonic'].update(version=2),
                       lambda c: c['photonic'].update(design='not-an-identifier'),
                       lambda c: c['photonic']['sources'].pop('netlist'),
                       lambda c: c['photonic']['sources'].update(verilog=1),
                       lambda c: c['photonic']['sources'].update(picplace='[1, 2]'),
                       lambda c: c['photonic']['sources'].update(picplace='{bad'),
                       lambda c: c['photonic'].update(netlist_from='abc'),
                       lambda c: c['photonic']['options'].update(colour='red'),
                       lambda c: c['photonic']['options'].update(util=-1),
                       lambda c: c['photonic']['options'].update(place_args=3),
                       lambda c: c['photonic']['options'].update(die_area='0,0,-1,5'),
                       lambda c: c['photonic']['options'].update(auto_orient=1),
                       lambda c: c.update(photonic_views={'Layout': {}}),
                       lambda c: c.update(photonic_views={'Placement': dict(input_hash='x', directory='d')})):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate(broken(change))
        q = clone(p); del pj.find_cell(q, cid)['photonic']; pj.find_cell(q, cid)['photonic_views'] = {}
        with self.assertRaises(ValueError): validate(q)
        q = clone(p); pj.find_cell(q, cid)['photonic']['options'] = {}   # older records: defaults fill in
        validate(q); self.assertEqual(pj.options(pj.find_cell(q, cid)['photonic'])['util'], 0.3)


class Steps(unittest.TestCase):
    """A Verilog cell: hand-written or imported text, no schematic devices."""
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(); self.work = Path(self.folder.name)/'work'
        self.p, self.cid = project_with_cell('flow')
        self.cell = pj.find_cell(self.p, self.cid); self.rec = self.cell['photonic']
        self.s = flow.Settings(root=r'C:\Flow\ApolloFlow')

    def tearDown(self):
        self.folder.cleanup()

    def states(self):
        return pj.states(self.p, self.cell, self.work)

    def test_states_follow_content(self):
        rec, cell, work = self.rec, self.cell, self.work
        self.assertEqual(self.states(), dict(inputs='ready', place='missing', route='missing'))
        rec['sources']['verilog'] = ''
        self.assertEqual(self.states()['inputs'], 'missing')
        rec['sources']['netlist'] = 'instances: {}\n'               # imported netlist: no Verilog needed
        self.assertEqual(self.states(), dict(inputs='done', place='ready', route='missing'))
        rec['sources']['verilog'] = VERILOG; rec['netlist_from'] = pj.text_hash(VERILOG)
        self.assertEqual(self.states()['inputs'], 'done')
        rec['sources']['verilog'] += '\n// edited'
        self.assertEqual(self.states()['inputs'], 'stale')
        (work/'place').mkdir(parents=True); (work/'place'/'output.log').write_text('error')
        self.assertEqual(self.states()['place'], 'failed')
        write_placement(work, 'flow')
        self.assertEqual(self.states()['place'], 'ready')    # outputs on disk, but not bound
        cell['photonic_views'] = {'Placement': pj.placement_view(rec, work)}
        self.assertEqual(self.states(), dict(inputs='stale', place='done', route='ready'))
        rec['options']['place_args'] = 'target_density=0.25'
        self.assertEqual(self.states()['place'], 'stale')
        rec['options']['place_args'] = ''
        config = json.loads(rec['sources']['picplace'])
        rec['sources']['picplace'] = json.dumps(config, indent=1)    # reformatting is not a change
        self.assertEqual(self.states()['place'], 'done')
        write_routing(work); cell['photonic_views']['Routing'] = pj.routing_view(self.p, rec, work)
        self.assertEqual(self.states()['route'], 'done')
        self.assertEqual(cell['photonic_views']['Routing']['summary']['num_routed'], 2)
        rec['options']['bend_radius'] = 10
        self.assertEqual(self.states()['route'], 'stale')
        rec['options']['bend_radius'] = 0.0
        (work/'place'/'flow_0.gp.yml').write_text('{"moved": 1}')    # a new placement makes routing stale
        self.assertEqual(self.states()['route'], 'stale')
        write_routing(work, dict(ROUTE, status='crash'))
        self.assertEqual(self.states()['route'], 'failed')
        validate(self.p)

    def test_materialize(self):
        self.rec['sources'].update(netlist='instances: {}\n', picplace=json.dumps(dict(yaml_input='x.yml', result_dir='r', gpu=0)))
        paths = pj.materialize(self.rec, self.work)
        self.assertEqual(paths['verilog'].read_text(), self.rec['sources']['verilog'])
        self.assertEqual(paths['netlist'].read_text(), 'instances: {}\n')
        config = json.loads(paths['picplace'].read_text())
        self.assertEqual(config, dict(yaml_input=['flow.yml'], gpu=0))
        self.assertIn('x.yml', self.rec['sources']['picplace'])      # the project's text is untouched
        pj.materialize(self.rec, self.work, verilog='module other (); endmodule\n')
        self.assertIn('other', paths['verilog'].read_text())          # generated text wins
        self.rec['sources']['verilog'] = ''; pj.materialize(self.rec, self.work)
        self.assertFalse(paths['verilog'].exists())                    # stale inputs are cleared

    def test_scripts(self):
        rec, work = self.rec, self.work
        with self.assertRaisesRegex(ValueError, 'Link a photonic PDK'): pj.netlist_script(self.s, self.p, self.cell, work)
        rec['options']['lefdef'] = 'lib/ports'
        with self.assertRaises(ValueError): pj.netlist_script(self.s, self.p, self.cell, work)   # relative, unsaved
        script, verilog = pj.netlist_script(self.s, self.p, self.cell, work, base=Path(r'C:\designs'))
        self.assertEqual(verilog, VERILOG)
        self.assertIn('verilog2yml.py '+flow._q(work/'inputs'/'flow.v')+' --lefdef /mnt/c/designs/lib/ports --out '
                      +flow._q(work/'inputs'/'flow.yml'), script)
        with self.assertRaises(ValueError): pj.place_script(self.s, rec, work)            # no netlist yet
        rec['sources']['netlist'] = '{}'; rec['options']['place_args'] = 'target_density=0.25'
        script = pj.place_script(self.s, rec, work)
        self.assertIn('PLACE_OUT='+flow._q(work/'place'), script)
        self.assertIn(flow._q(work/'inputs'/'picplace.json')+' target_density=0.25', script)
        with self.assertRaises(ValueError): pj.route_script(self.s, self.p, rec, work)    # no placement yet
        write_placement(work, 'flow'); rec['options'].update(cells='/lib/gds', bend_radius=10)
        script = pj.route_script(self.s, self.p, rec, work)
        self.assertIn('--cells /lib/gds --bend-radius 10.0', script); self.assertIn('--out '+flow._q(work/'route'), script)

    def test_view_rows(self):
        cell, rec, work = self.cell, self.rec, self.work
        rows = lambda: pj.view_rows(self.p, cell, work)
        self.assertEqual(rows(), [('Netlist', 'Not generated', ''), ('Placement', 'Absent', ''), ('Routing', 'Absent', '')])
        rec['sources']['netlist'] = 'instances: {}\n'; rec['netlist_from'] = pj.text_hash(rec['sources']['verilog'])
        write_placement(work, 'flow'); cell['photonic_views'] = {'Placement': pj.placement_view(rec, work)}
        write_routing(work); cell['photonic_views']['Routing'] = pj.routing_view(self.p, rec, work)
        self.assertEqual(rows(), [
            ('Netlist', 'Current', 'flow.yml · generated from Verilog'),
            ('Placement', 'Current', '0 est. crossings · IL max 0.345 dB · 26 s'),
            ('Routing', 'Current', '2/3 nets routed (66.7 %) · status ok')])
        rec['options']['route_args'] = '--timeout 10'
        self.assertEqual(rows()[2][1], 'Stale')
        import shutil; shutil.rmtree(work)                       # bound, but not on this computer
        self.assertEqual([r[1] for r in rows()], ['Current', 'Missing files', 'Missing files'])

    def test_automation_lists_photonic_views(self):
        from icstudio.design_automation import inspect
        write_placement(self.work, 'flow'); self.rec['sources']['netlist'] = '{}'
        self.cell['photonic_views'] = {'Placement': pj.placement_view(self.rec, self.work)}
        views = {c['id']: c['views'] for c in inspect(self.p)['cells']}
        self.assertEqual(views[self.cid], ['schematic', 'photonic', 'photonic placement'])
        self.assertEqual(views[self.p['top']], ['schematic'])

    def test_workdir(self):
        self.assertEqual(pj.workdir('/runs', 'p1', 'c1'), Path('/runs')/'p1'/'photonics'/'c1')


class Import(unittest.TestCase):
    def test_folder_project(self):
        with tempfile.TemporaryDirectory() as folder:
            old = Path(folder)/'Old_PIC'; old.mkdir()
            (old/'project.json').write_text(json.dumps(dict(format=1, name='Old PIC', design='Old_PIC', lefdef='cells',
                                                            cells='/abs/gds', util=0.2, place_args='target_density=0.25')))
            (old/'Old_PIC.v').write_text('module Old_PIC (); endmodule\n'); (old/'Old_PIC.yml').write_text('instances: {}\n')
            (old/'picplace.json').write_text(json.dumps(dict(yaml_input=['Old_PIC.yml'], gpu=1)))
            write_placement(old, 'Old_PIC'); write_routing(old)
            p = example('empty'); jobs = Path(folder)/'runs'
            cid = pj.import_folder_project(p, old, jobs); validate(p)
            cell = pj.find_cell(p, cid); rec = cell['photonic']
            self.assertEqual((cell['name'], rec['design']), ('Old_PIC', 'Old_PIC'))
            self.assertEqual(rec['sources']['netlist'], 'instances: {}\n')
            o = pj.options(rec)
            self.assertEqual((o['lefdef'], o['cells'], o['util']), (str(old/'cells'), '/abs/gds', 0.2))
            work = pj.workdir(jobs, p['id'], cid)
            self.assertEqual(pj.states(p, cell, work), dict(inputs='done', place='done', route='done'))
            self.assertEqual(pj.find_cell(p, pj.import_folder_project(p, old, jobs))['name'], 'Old_PIC_2')
            with self.assertRaises(ValueError): pj.import_folder_project(p, Path(folder)/'missing', jobs)


if __name__ == '__main__':
    unittest.main()
