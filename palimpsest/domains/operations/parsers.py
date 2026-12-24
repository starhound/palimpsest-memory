"""Optional preinstalled grammar parsers. No downloads or model calls at runtime."""
import importlib
from bisect import bisect_right

def extract_tree_with_outcome(text, path, language, *, deadline=None, worker=None):
    """Return structural evidence and a conservative per-file parser outcome."""
    if language not in {'javascript', 'typescript', 'go', 'rust', 'java'}:
        return [], [], 'unsupported_grammar'
    from palimpsest.parser_worker import extract_tree_bounded
    return extract_tree_bounded(
        text, path, language, deadline=deadline, worker=worker
    )


def _extract_tree_with_outcome_in_worker(text, path, language):
    """Run only inside the isolated worker; construct fresh parser state per file."""
    try:
        from tree_sitter import Language, Parser
        module=importlib.import_module('tree_sitter_'+language)
    except ImportError:
        return [], [], 'parser_unavailable'
    try:
        capsule=module.language_tsx() if language=='typescript' and str(path).endswith('.tsx') else module.language_typescript() if language=='typescript' else module.language()
    except (AttributeError, TypeError, ValueError):
        return [], [], 'unsupported_grammar'
    try:
        grammar = Language(capsule)
        parser = Parser(grammar)
    except (TypeError, ValueError):
        return [], [], 'unsupported_grammar'
    source = text.encode()
    tree = parser.parse(source)
    if tree.root_node.has_error: return [], [], 'syntax_error'
    # Avoid transient native Point.row wrappers: complex JSX reproducibly
    # crashed under CPython 3.10. UTF-8 byte offsets have the same newline
    # coordinates and preserve multibyte/CRLF source spans.
    line_starts = [0] + [i+1 for i, byte in enumerate(source) if byte == 10]
    def line_at(offset): return bisect_right(line_starts, offset)
    symbols=[]; edges=[]
    declarations={'function_declaration':'function','function_definition':'function','function_item':'function','method_definition':'function','method_declaration':'function','class_declaration':'class','class_definition':'class','struct_item':'type','enum_item':'type','trait_item':'type','interface_declaration':'type','type_alias_declaration':'type','type_spec':'type'}
    def value(node): return node.text.decode('utf-8') if node else None
    def walk(node,scope=''):
        kind=declarations.get(node.type); name=value(node.child_by_field_name('name'))
        if node.type=='variable_declarator' and node.child_by_field_name('value') and node.child_by_field_name('value').type in {'arrow_function','function_expression'}:
            kind='function'
        next_scope=scope
        if kind and name:
            qualified=(scope+'.' if scope else '')+name
            signature=value(node.child_by_field_name('parameters'))
            symbols.append({'name':name,'qualified_name':qualified,'kind':kind,'line':line_at(node.start_byte),'end_line':line_at(node.end_byte),'signature':signature})
            next_scope=qualified
        if node.type in {'call_expression','method_invocation'}:
            target=value(node.child_by_field_name('function') or node.child_by_field_name('name'))
            if target: edges.append({'target_name':target,'kind':'call','line':line_at(node.start_byte)})
        if node.type=='import_specifier':
            target=value(node.child_by_field_name('name'))
            if target: edges.append({'target_name':target,'kind':'import','line':line_at(node.start_byte)})
        if node.type in {'import_statement','import_declaration','use_declaration'}:
            source=node.child_by_field_name('source') or node.child_by_field_name('path') or node.child_by_field_name('argument')
            if source: edges.append({'target_name':value(source).strip('"\''),'kind':'import','line':line_at(node.start_byte)})
        for child in node.named_children: walk(child,next_scope)
    walk(tree.root_node)
    outcome = 'declarations' if symbols else 'no_declarations'
    return symbols, edges, outcome


def extract_tree(text, path, language):
    """Compatibility wrapper for callers that only need extracted rows."""
    symbols, edges, _ = extract_tree_with_outcome(text, path, language)
    return symbols, edges
