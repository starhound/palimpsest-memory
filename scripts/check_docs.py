"""Validate curated docs, navigation, diagrams and the built Pages artifact."""
from html.parser import HTMLParser
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]

class Page(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.ids=set(); self.links=[]; self.images=[]
        self.feed(text)
    def handle_starttag(self, tag, attrs):
        data=dict(attrs)
        if data.get('id'): self.ids.add(data['id'])
        if tag=='a' and data.get('href'): self.links.append(data['href'])
        if tag=='img' and data.get('src'): self.images.append((data['src'],data.get('alt','')))

def svg_errors(text):
    """Static diagrams explain themselves and contain no executable content."""
    errors=[]
    try: root=ET.fromstring(text)
    except ET.ParseError: return ['invalid SVG XML']
    tags={e.tag.rsplit('}',1)[-1].lower() for e in root.iter()}
    if root.tag.rsplit('}',1)[-1]!='svg' or not root.get('viewBox'):
        errors.append('missing SVG viewBox')
    for name in ('title','desc'):
        if not any(e.tag.rsplit('}',1)[-1]==name and ''.join(e.itertext()).strip() for e in root):
            errors.append('missing accessible '+name)
    if tags & {'script','foreignobject','iframe','image','use'}:
        errors.append('active or externally loaded SVG content')
    for e in root.iter():
        for key in e.attrib:
            key=key.rsplit('}',1)[-1].lower()
            if key.startswith('on') or key=='href': errors.append('active SVG attribute')
    return errors

def nav_errors(config, docs):
    """Every page has one home; top-level sections begin with an overview."""
    errors=[]; seen=[]
    def walk(items):
        for item in items:
            if isinstance(item,str):seen.append(item)
            elif isinstance(item,dict):
                for value in item.values():
                    if isinstance(value,list):walk(value)
                    elif isinstance(value,str):seen.append(value)
    sections=config.get('nav',[])
    if not 4<=len(sections)<=7:errors.append('navigation must have 4–7 top-level sections')
    for section in sections:
        if not isinstance(section,dict) or len(section)!=1:
            errors.append('invalid top-level navigation section');continue
        items=next(iter(section.values()))
        if not isinstance(items,list) or not items or not isinstance(items[0],str):
            errors.append('section needs an overview page first')
    walk(sections)
    for name in set(seen):
        if seen.count(name)!=1:errors.append('duplicate navigation page '+name)
        if not (docs/name).is_file():errors.append('missing navigation page '+name)
    for path in docs.rglob('*.md'):
        if path.relative_to(docs).as_posix() not in seen:errors.append('orphan navigation page '+str(path.relative_to(docs)))
    return errors

def rendered_target(site, page, target, mount):
    """Resolve relative or root-relative links under the configured site mount."""
    if not target:
        return page
    if target.startswith('/'):
        if target == mount.rstrip('/') or target.startswith(mount):
            target = target[len(mount.rstrip('/')):]
        return (site / unquote(target).lstrip('/')).resolve()
    return (page.parent / unquote(target)).resolve()


def main():
    import yaml
    config=yaml.load((ROOT/'mkdocs.yml').read_text(),Loader=yaml.BaseLoader)
    errors=nav_errors(config,ROOT/'docs/site')
    mount=urlsplit(config.get('site_url','')).path.rstrip('/')+'/'
    for path in (ROOT/'docs/site/assets/diagrams').glob('*.svg'):
        errors.extend(str(path)+': '+error for error in svg_errors(path.read_text()))
    pages=[ROOT/'README.md', *sorted((ROOT/'docs/site').rglob('*.md'))]
    for path in pages:
        text=path.read_text()
        if text.count('```') % 2: errors.append(f'{path}: unbalanced code fences')
        for word in ('CodeGraph','Promptfoo','Langfuse','OpenMemory','Graphiti','Mem0','retired'):
            if word.lower() in text.lower(): errors.append(f'{path}: non-current feature mention {word}')
        for target in re.findall(r'\[[^\]]*\]\(([^)]+)\)',text):
            if '://' in target or target.startswith('#'): continue
            if not (path.parent/target.split('#')[0]).exists(): errors.append(f'{path}: missing {target}')
    site=ROOT/'site'
    html={p:Page(p.read_text()) for p in site.rglob('*.html')}
    if not html: errors.append('build the site before checking')
    for path,page in html.items():
        for href in page.links:
            if href.startswith(('http:','https:','mailto:','javascript:','//')): continue
            link=urlsplit(href)
            fragment=unquote(link.fragment)
            resolved=rendered_target(site,path,link.path,mount)
            if resolved.is_dir(): resolved=resolved/'index.html'
            if not resolved.exists(): errors.append(f'{path}: missing rendered link {href}')
            elif fragment and resolved in html and fragment not in html[resolved].ids:
                errors.append(f'{path}: missing rendered anchor {href}')
        for src,alt in page.images:
            if src.startswith(('http:','https:','data:','//')):continue
            target=rendered_target(site,path,urlsplit(src).path,mount)
            if not target.is_file():errors.append(f'{path}: missing rendered image {src}')
            if 'assets/diagrams/' in src and not alt.strip():errors.append(f'{path}: diagram needs alt text')
    if errors: raise SystemExit('\n'.join(errors))
    print(f'Documentation validation passed: {len(pages)} Markdown files, {len(html)} rendered HTML pages; navigation, links, anchors and static diagrams verified')

if __name__=='__main__': main()
