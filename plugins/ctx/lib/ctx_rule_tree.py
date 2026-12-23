"""Resolve the expected rule tree. No provider calls, writes or rule delivery."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path


def mask_code_spans(line: str) -> str:
    """Hide matched backtick spans, preserving offsets and line boundaries."""
    chars = list(line)
    position = 0
    token_pattern = re.compile(r'<!--|`+')
    while opening := token_pattern.search(line, position):
        position = opening.end()
        if opening[0] == '<!--':
            end = line.find('-->', position)
            position = len(line) if end < 0 else end + 3
            continue
        prefix = line[:opening.start()]
        if (len(prefix) - len(prefix.rstrip('\\'))) % 2:
            continue
        closing = re.compile(r'(?<!`)`{' + str(len(opening[0])) + r'}(?!`)').search(line, position)
        if closing is None:
            continue
        chars[opening.start():closing.end()] = [
            char if char in '\r\n' else ' '
            for char in line[opening.start():closing.end()]]
        position = closing.end()
    return ''.join(chars)


def mask_markdown_code(text: str) -> list[str]:
    """Mask multiline inline code without pairing delimiters across fences."""
    result, prose = [], []
    fence = None
    for line in text.splitlines(keepends=True):
        delimiter = re.match(r'^\s*(`{3,}|~{3,})', line)
        if fence:
            result.append(line)
            if (delimiter and delimiter[1][0] == fence[0]
                    and len(delimiter[1]) >= len(fence)
                    and not line[delimiter.end():].strip()):
                fence = None
        elif delimiter:
            result.append(mask_code_spans(''.join(prose)))
            prose.clear()
            result.append(line)
            fence = delimiter[1]
        else:
            prose.append(line)
    result.append(mask_code_spans(''.join(prose)))
    return ''.join(result).splitlines()


def index_lines(text: str):
    """Yield (line number, original line, import remainder or None).

    Only standalone @ lines are imports, including AGY's @[label](path).
    Markdown links without @ remain on-demand references. Frontmatter, HTML comments and fenced examples are not imports.
    """
    fence = None
    comment = False
    frontmatter = False
    masked = mask_markdown_code(text)
    for number, original in enumerate(text.splitlines(), 1):
        line = masked[number - 1]
        if number == 1 and line.lstrip('\ufeff').strip() == '---':
            frontmatter = True
            yield number, original, None
            continue
        if frontmatter:
            if line.strip() in ('---', '...'):
                frontmatter = False
            yield number, original, None
            continue
        if fence:
            closing = re.match(r'^\s*(`{3,}|~{3,})\s*$', line)
            if closing and closing[1][0] == fence[0] and len(closing[1]) >= len(fence):
                fence = None
            yield number, original, None
            continue
        visible = ''
        while line:
            if comment:
                end = line.find('-->')
                if end < 0:
                    break
                line, comment = line[end + 3:], False
            else:
                start = line.find('<!--')
                if start < 0:
                    visible += line
                    break
                visible += line[:start]
                line, comment = line[start + 4:], True
        opening = re.match(r'^\s*(`{3,}|~{3,})', visible)
        if opening:
            fence = opening[1]
            yield number, original, None
            continue
        stripped = visible.strip()
        raw = stripped[1:].strip() if stripped.startswith('@') else None
        yield number, original, raw or None


AGY_IMPORT = re.compile(r'\[[^\[\]\r\n]+\]\((<[^<>\r\n]+>|(?:\\ |[^\s()])+?)\)(?:[ \t]+#.*)?')


def import_path(raw: str) -> str:
    """Read a plain @path or AGY @[label](path); never expand shell or URL syntax."""
    if raw.startswith('['):
        match = AGY_IMPORT.fullmatch(raw)
        if not match:
            raise ValueError('unsupported_import_syntax')
        target = match[1]
        if target.startswith('<') and target.endswith('>'):
            target = target[1:-1]
        if not target.strip() or target.startswith('//') or '#' in target or '?' in target:
            raise ValueError('unsupported_path')
        path = target.replace('\\ ', ' ')
    else:
        if raw.startswith(('"', "'")):
            raise ValueError('unsupported_import_syntax')
        token = re.match(r'(?:\\ |[^\s])+', raw)
        if not token:
            raise ValueError('empty_import')
        rest = raw[token.end():].strip()
        if rest and not rest.startswith('#'):
            raise ValueError('unexpected_import_suffix')
        path = token[0].replace('\\ ', ' ')
    if '\x00' in raw or '$' in path or re.match(r'^[A-Za-z][\w+.-]*:', path):
        raise ValueError('unsupported_path')
    return path


@dataclass
class RuleTree:
    root: str
    files: list[dict] = field(default_factory=list)
    edges: list[dict] = field(default_factory=list)
    issues: list[dict] = field(default_factory=list)
    # Adapters can use precisely the text that was hashed, without rereading
    # files that might have changed. CLI reports never include this content.
    texts: dict[str, str] = field(default_factory=dict, repr=False)

    def metadata(self):
        return {
            'schema_version': 1,
            'kind': 'expected_rule_tree',
            'root': self.root,
            'complete': not self.issues,
            'delivery': 'not_observed',
            'files': self.files,
            'edges': self.edges,
            'issues': self.issues,
        }


def resolve_tree(root: Path, *, max_files=500, max_depth=32,
                 max_file_bytes=2_000_000, max_total_bytes=20_000_000,
                 max_edges=5000) -> RuleTree:
    """Depth-first index order, resolving each import from its containing file.

    A real file appears once, but every import edge remains visible. Symlink
    aliases therefore deduplicate without hiding their source references.
    Missing files, cycles and exceeded bounds produce an incomplete tree.
    """
    if min(max_files, max_file_bytes, max_total_bytes, max_edges) < 1 or max_depth < 0:
        raise ValueError('Invalid rule tree limits')
    tree = RuleTree(str(root.absolute()))
    active, attempted = set(), set()
    total_bytes = 0

    def fail(kind, path, parent, line):
        tree.issues.append(dict(kind=kind, path=str(path), parent=parent, line=line))
        return 'error'

    def visit(path, depth, parent=None, line=None):
        nonlocal total_bytes
        try:
            path = path.expanduser().resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            return fail('unresolvable_path', path, parent, line)
        key = str(path)
        if parent is None:
            tree.root = key
        if key in active:
            return fail('cycle', path, parent, line)
        if key in tree.texts:
            return 'duplicate'
        if key in attempted:
            return 'error'
        if depth > max_depth:
            return fail('depth_limit', path, parent, line)
        if len(attempted) >= max_files:
            return fail('file_count_limit', path, parent, line)
        attempted.add(key)
        try:
            if not path.is_file():
                return fail('not_a_file', path, parent, line)
            allowance = min(max_file_bytes, max_total_bytes - total_bytes)
            with path.open('rb') as stream:
                data = stream.read(allowance + 1)
            if len(data) > allowance:
                kind = 'file_size_limit' if allowance == max_file_bytes else 'total_size_limit'
                return fail(kind, path, parent, line)
            text = data.decode('utf-8')
        except UnicodeError:
            return fail('invalid_utf8', path, parent, line)
        except OSError:
            return fail('unreadable_file', path, parent, line)
        total_bytes += len(data)
        tree.texts[key] = text
        tree.files.append(dict(path=key, order=len(tree.files), depth=depth,
                               parent=parent, line=line, bytes=len(data), chars=len(text),
                               sha256=hashlib.sha256(data).hexdigest()))
        active.add(key)
        for number, _original, raw in index_lines(text):
            if raw is None:
                continue
            if len(tree.edges) >= max_edges:
                fail('edge_count_limit', path, key, number)
                break
            edge = dict(parent=key, line=number, raw=raw, target=None, status='error')
            tree.edges.append(edge)
            try:
                target = Path(import_path(raw)).expanduser()
                if not target.is_absolute():
                    target = path.parent / target
                edge['target'] = str(target.resolve(strict=False))
            except (OSError, RuntimeError, ValueError) as exc:
                kind = str(exc) if isinstance(exc, ValueError) else 'unresolvable_path'
                fail(kind, raw, key, number)
                continue
            edge['status'] = visit(target, depth + 1, key, number)
        active.remove(key)
        return 'included'

    visit(root, 0)
    return tree


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('path', type=Path, help='Project directory or index file')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    root = args.path.expanduser()
    if root.is_dir():
        root /= 'AGENTS.md'
    report = resolve_tree(root).metadata()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print('Expected rule tree — delivery not observed')
        for entry in report['files']:
            print(f"{'  ' * entry['depth']}{entry['path']} ({entry['chars']} chars)")
        for edge in report['edges']:
            if edge['status'] == 'duplicate':
                print(f"Duplicate: {edge['parent']}:{edge['line']} -> {edge['target']}")
        for issue in report['issues']:
            print(f"Incomplete: {issue['kind']}: {issue['path']} (from {issue['parent']}:{issue['line']})")
    return 0 if report['complete'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
