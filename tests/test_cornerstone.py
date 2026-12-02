"""The CORNERSTONE photonic PDK as a regular Studio technology package: scan, symbols, registry, hub."""
import json
from pathlib import Path
import tempfile
import unittest

from icstudio import cornerstone as cs
from icstudio.catalog import create_device, parameter_values
from icstudio.model import example, validate
from icstudio.symbol_io import validate_symbol


def port(name, x, y, orientation, kind='optical'):
    return dict(name=name, x=x, y=y, orientation=orientation, width=0.5, layer='L1_0', layer_name='WG', port_type=kind)


# Optical pins sit 10 µm inside the outline: the inferred LEF halo is 10.
CELLS = {
    'gc': dict(cell='gc_full_name', size=[50, 40], origin_shift=[0, 0],
               ports=[port('o1', 10, 20, 180), port('o2', 25, 30, 90, 'vertical_te')]),
    'mmi1x2': dict(cell='mmi1x2', size=[60, 40], ports=[port('o1', 10, 20, 180), port('o2', 50, 25, 0),
                                                         port('o3', 50, 15, 0)]),
    'heater': dict(cell='heater', size=[80, 40], ports=[port('o1', 10, 20, 180), port('o2', 70, 20, 0),
                                                         port('e1', 40, 30, 90, 'electrical'),
                                                         port('e2', 40, 10, 270, 'electrical')]),
}
LYP = ('<?xml version="1.0"?><layer-properties><properties><source>1/0@1</source><name>WG</name>'
       '<fill-color>#ff8000</fill-color></properties><properties><source>41/0@1</source><name>M1 - metal</name>'
       '</properties></layer-properties>')


def write_cornerstone(root, process='si220', cells=CELLS, lyp=True, gds=('gc', 'mmi1x2')):
    """A cell_GDS_conversion-shaped folder with one process; returns its ports.json folder."""
    root = Path(root)
    lefdef = root/cs.LEFDEF.format(p=process); lefdef.mkdir(parents=True, exist_ok=True)
    for name, entry in cells.items():
        (lefdef/f'{name}.ports.json').write_text(json.dumps({name: entry}), encoding='utf-8')
    if gds:
        folder = root/cs.GDS.format(p=process); folder.mkdir(parents=True, exist_ok=True)
        for name in gds: (folder/f'{name}.gds').write_bytes(b'GDS:'+name.encode())
    if lyp:
        path = root/cs.LYP.format(p=process); path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(LYP, encoding='utf-8')
    (root/'cspdk').mkdir(exist_ok=True); (root/'cspdk'/'LICENSE').write_text('MIT', encoding='utf-8')
    return lefdef


def linked_project(folder, process='si220'):
    """(project, registry key): an empty project linked to a registered fixture package."""
    from icstudio.pdks import PDKRegistry
    from icstudio import project_hub
    lefdef = write_cornerstone(Path(folder)/'conversion', process)
    registry = PDKRegistry(Path(folder)/'registry')
    key = registry.register_local(lefdef)
    rows, _ = project_hub.inventory(registry, bundled=[])
    row = next(r for r in rows if r['key'] == key)
    return project_hub.build_project(registry, row, 'pic', 'empty')['project'], key


def place(project, cell, model, name, at=(0, 0), **params):
    d = create_device(project['pdk'], model, name, *at)
    d['model_params'].update(params); cell['devices'].append(d)
    return d


class Detect(unittest.TestCase):
    def test_folders(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            lefdef = write_cornerstone(root)
            for chosen in (lefdef, root/cs.GDS.format(p='si220'), root/'cspdk'/'cspdk'/'si220', root):
                with self.subTest(chosen=chosen):
                    self.assertEqual(cs.detect(chosen), (root, 'si220'))
            write_cornerstone(root, 'sin300')
            with self.assertRaises(ValueError): cs.detect(root)           # two processes: pick one
            self.assertEqual(cs.detect(root/cs.LEFDEF.format(p='sin300')), (root, 'sin300'))
            self.assertIsNone(cs.detect(Path(folder)/'..'))
            from icstudio.pdk_import import detect_root
            self.assertEqual(detect_root(lefdef), (lefdef, 'cornerstone'))
            with self.assertRaises(ValueError): detect_root(Path(folder)/'nothing-here')


class Scan(unittest.TestCase):
    def test_package(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve(); write_cornerstone(root)
            m = cs.scan(root/cs.LEFDEF.format(p='si220'))
            self.assertEqual((m['id'], m['family'], m['source_root']), ('cornerstone-si220', 'cornerstone', str(root)))
            self.assertEqual(sorted(m['files']), sorted([
                'cspdk/LICENSE', 'cspdk/cspdk/si220/klayout/layers.lyp',
                'cspdk/tests/gds_ref_si220/gc.gds', 'cspdk/tests/gds_ref_si220/mmi1x2.gds',
                'cspdk_lefdef/tests/gds_ref_si220/gc.ports.json', 'cspdk_lefdef/tests/gds_ref_si220/heater.ports.json',
                'cspdk_lefdef/tests/gds_ref_si220/mmi1x2.ports.json']))
            tech = m['technology']
            self.assertEqual(tech['photonic'], dict(platform='CORNERSTONE', process='si220', halo=10.0,
                                                    lefdef='cspdk_lefdef/tests/gds_ref_si220', gds='cspdk/tests/gds_ref_si220'))
            self.assertEqual([(l['name'], l['gds'], l['color']) for l in tech['layers']],
                             [('WG', 1, '#ff8000'), ('M1', 41, '#68a6f4')])
            catalog = tech['simulation']['catalog']
            self.assertEqual(sorted(catalog), ['gc', 'heater', 'mmi1x2'])
            gc = catalog['gc']
            self.assertEqual((gc['kind'], gc['prefix'], gc['model'], gc['pin_order'], gc['category']),
                             ('PDK', 'X', 'gc', ['o1', 'o2'], 'Photonic'))
            self.assertEqual(gc['photonic']['cell'], 'gc_full_name'); self.assertEqual(gc['photonic']['gds'], 'cspdk/tests/gds_ref_si220/gc.gds')
            self.assertEqual(catalog['heater']['photonic']['gds'], '')     # no layout for this cell
            self.assertEqual(catalog['mmi1x2']['category'], 'MMIs')
            p = example('empty'); p['pdk'] = tech; validate(p)              # a valid project technology
            self.assertEqual(m['revision'], cs.scan(root/cs.LEFDEF.format(p='si220'))['revision'])   # reproducible
            (root/cs.GDS.format(p='si220')/'gc.gds').write_bytes(b'changed')
            self.assertNotEqual(m['revision'], cs.scan(root/cs.LEFDEF.format(p='si220'))['revision'])

    def test_layers_from_ports_without_lyp(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve(); write_cornerstone(root, 'sin200', lyp=False, gds=())
            tech = cs.scan(root/cs.LEFDEF.format(p='sin200'))['technology']
            self.assertEqual([(l['name'], l['gds'], l['datatype']) for l in tech['layers']], [('WG', 1, 0)])
            self.assertEqual(tech['photonic']['gds'], '')

    def test_unusable_cells(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            bad = dict(CELLS, **{'bad-name': CELLS['gc']})
            lefdef = write_cornerstone(root, cells=bad)
            (lefdef/'broken.ports.json').write_text('{', encoding='utf-8')
            notes = []
            m = cs.scan(lefdef, notes.append)
            self.assertEqual(sorted(m['technology']['simulation']['catalog']), ['gc', 'heater', 'mmi1x2'])
            self.assertTrue(any('broken.ports.json' in n for n in notes) and any('bad-name' in n for n in notes))
            for f in lefdef.glob('*'): f.unlink()
            with self.assertRaises(ValueError): cs.scan(lefdef)

    def test_validate_cell(self):
        cs.validate_cell('ok', CELLS['mmi1x2'])
        for cell, entry in (('9bad', CELLS['gc']), ('c', dict(CELLS['gc'], size=[0, 1])),
                            ('c', dict(CELLS['gc'], ports=[])),
                            ('c', dict(CELLS['gc'], ports=[port('o1', 0, 0, 0), port('O1', 1, 1, 0)])),
                            ('c', dict(CELLS['gc'], ports=[port('o1', 'x', 0, 0)]))):
            with self.subTest(cell=cell, entry=entry), self.assertRaises(ValueError):
                cs.validate_cell(cell, entry)


class Symbols(unittest.TestCase):
    def test_resistor_sized_square(self):
        s = cs.default_symbol('heater', CELLS['heater'])
        validate_symbol(s, [p['name'] for p in CELLS['heater']['ports']])
        self.assertEqual(s['primitives'][0], {'kind': 'rect', 'points': [[-40, -40], [40, 40]]})
        # Each pin on the side its port faces, 10 units out like a resistor's terminals at ±50.
        self.assertEqual(s['pins'], {'o1': [-50, 0], 'o2': [50, 0], 'e1': [0, -50], 'e2': [0, 50]})
        self.assertEqual(s['pin_order'], ['o1', 'o2', 'e1', 'e2'])
        stubs = {tuple(map(tuple, p['points'])): p.get('color') for p in s['primitives'] if p['kind'] == 'line'}
        self.assertEqual(stubs[((-50, 0), (-40, 0))], cs.OPTICAL_COLOR)
        self.assertIsNone(stubs[((0, -50), (0, -40))])                     # electrical: normal ink
        self.assertEqual(s['pin_meta']['e1'], {'direction': 'passive', 'role': 'analog'})
        mmi = cs.default_symbol('mmi1x2', CELLS['mmi1x2'])
        self.assertEqual(mmi['pins'], {'o1': [-50, 0], 'o2': [50, -10], 'o3': [50, 10]})   # upper port on top

    def test_many_ports_grow_the_square(self):
        ports = [port(f'o{i}', 0, i, 180) for i in range(6)]
        s = cs.default_symbol('array', dict(size=[10, 10], ports=ports))
        self.assertEqual(s['primitives'][0]['points'], [[-40, -60], [40, 60]])
        self.assertEqual([s['pins'][f'o{i}'] for i in range(6)], [[-50, y] for y in (50, 30, 10, -10, -30, -50)])
        huge = [port(f'o{i}', 0, i, 0) for i in range(90)]
        s = cs.default_symbol('huge', dict(size=[10, 10], ports=huge))
        validate_symbol(s, [p['name'] for p in huge])                       # still within ±500
        self.assertTrue(all(v % 10 == 0 for pt in s['pins'].values() for v in pt))


class InProject(unittest.TestCase):
    def test_registry_hub_and_devices(self):
        from icstudio import project_hub
        from icstudio.pdks import PDKRegistry
        with tempfile.TemporaryDirectory() as folder:
            registry = PDKRegistry(Path(folder)/'registry')
            rows, _ = project_hub.inventory(registry, bundled=[])
            setup = next(r for r in rows if r['family'] == 'cornerstone')
            self.assertEqual((setup['status'], setup['name']), ('Add installation', 'CORNERSTONE photonics'))
            p, key = linked_project(folder)
            self.assertTrue(key.startswith('cornerstone-si220@'))
            self.assertEqual(p['pdk']['package_lock']['id'], 'cornerstone-si220')
            self.assertTrue(Path(p['pdk']['package_root'], p['pdk']['photonic']['lefdef']).is_dir())
            cell = p['cells'][0]
            d = place(p, cell, 'heater', 'H1', orient='FS', fixed='yes', x='12.5', loss='0.2')
            self.assertEqual(d['symbol']['pins']['e1'], [0, -50])               # its own, editable copy
            values = parameter_values(p['pdk']['simulation']['catalog']['heater'], d)
            self.assertEqual(values, dict(orient=6, fixed=1, x=12.5, y=0, loss=0.2))
            plain = place(p, cell, 'heater', 'H2')                          # orientation: automatic by default
            self.assertEqual(parameter_values(p['pdk']['simulation']['catalog']['heater'], plain)['orient'], 8)
            validate(p)
            d['model_params']['orient'] = 'NE'
            with self.assertRaises(ValueError): validate(p)
            d['model_params'].update(orient='N', loss='-1')
            with self.assertRaises(ValueError): validate(p)

    def test_edited_symbol_is_kept(self):
        with tempfile.TemporaryDirectory() as folder:
            p, _ = linked_project(folder)
            d = place(p, p['cells'][0], 'mmi1x2', 'S1')
            d['symbol']['primitives'].append({'kind': 'ellipse', 'points': [[-20, -20], [20, 20]]})
            d['symbol']['pins']['o2'] = [50, -20]
            validate(p)


if __name__ == '__main__':
    unittest.main()
