"""Docs structure regressions; stdlib only, no browser or engine service."""
from pathlib import Path
import tempfile
import unittest
from scripts.check_docs import Page, nav_errors, rendered_target, svg_errors

class DocsStructureTests(unittest.TestCase):
    def test_project_site_links_resolve_with_exact_mount_prefix(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            page=root/'guide'/'index.html'
            mount='/palimpsest-memory/'
            self.assertEqual(rendered_target(root,page,mount,mount),root)
            self.assertEqual(rendered_target(root,page,mount+'assets/chart.svg',mount),root/'assets'/'chart.svg')
            self.assertEqual(rendered_target(root,page,'/palimpsest-memory-other/',mount),root/'palimpsest-memory-other')
            self.assertEqual(rendered_target(root,page,'../reference/',mount),root/'reference')
            self.assertEqual(rendered_target(root,page,'',mount),page)

    def test_parser_tracks_images_and_alt(self):
        p=Page('<h2 id="gates">Read</h2><a href="../engine/">Engine</a><img src="assets/diagrams/system.svg" alt="Authority boundary">')
        self.assertEqual(p.images,[('assets/diagrams/system.svg','Authority boundary')])
        self.assertEqual(p.links,['../engine/']);self.assertIn('gates',p.ids)

    def test_static_diagram_needs_accessible_title_description_and_viewbox(self):
        self.assertTrue(svg_errors('<svg/>'))
        good='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><title>Flow</title><desc>Two steps</desc><path d="M1 1L9 9"/></svg>'
        self.assertEqual(svg_errors(good),[])
        self.assertTrue(svg_errors(good.replace('<path','<script>bad</script><path')))
        self.assertTrue(svg_errors(good.replace('<path','<path onload="bad" ')))
        self.assertTrue(svg_errors(good.replace('<path','<image href="https://example.test/a"/><path')))

    def test_invalid_svg_is_a_reported_error(self):
        self.assertIn('invalid SVG XML',svg_errors('<svg'))

    def test_navigation_has_one_home_per_page_and_section_overviews(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            for name in ('start','guides','engine','run'):(root/(name+'.md')).write_text('# '+name)
            config={'nav':[{n:[n+'.md']} for n in ('start','guides','engine','run')]}
            self.assertEqual(nav_errors(config,root),[])
            config['nav'][0]['start'].append('engine.md')
            self.assertIn('duplicate navigation page engine.md',nav_errors(config,root))
            config['nav'][0]['start'].pop()
            (root/'orphan.md').write_text('# Hidden page')
            self.assertIn('orphan navigation page orphan.md',nav_errors(config,root))
            config['nav'][0]['start']=[{'Tutorial':'start.md'}]
            self.assertIn('section needs an overview page first',nav_errors(config,root))

    def test_navigation_does_not_grow_into_an_unbounded_top_level(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIn('navigation must have 4–7 top-level sections',nav_errors({'nav':[]},Path(d)))

if __name__=='__main__':unittest.main()
