"""Explicit single-scope memory grants for a trusted agent host. No discovery."""
import argparse
import json
import os
import re
import stat
import sys
import time
from datetime import datetime, timezone

from .authority_client import AuthorityClient, AuthorityClientError
from .redaction import redact

LAYERS = ('user', 'operational', 'project', 'agent', 'working', 'episodic')
_SLUG = r'[a-z][a-z0-9_-]{0,31}'
_ACTOR = f'{_SLUG}/{_SLUG}'


def _now():
    return int(time.time())


def _valid(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) and not redact(value)[1]


def _grant(names):
    if not isinstance(names, list) or not all(_valid(name, _ACTOR) for name in names):
        raise PermissionError('invalid layer grant')
    return frozenset(names)


def _safe(text):
    return isinstance(text, str) and 0 < len(text) <= 4096 and text.strip() and not redact(text)[1]


class Layer:
    """Bind one operator-supplied profile/agent to one dedicated authority scope."""

    def __init__(self, policy, env):
        required = {'actor', 'layer', 'group', 'workspace', 'endpoint'}
        if (not isinstance(policy, dict) or not required <= policy.keys()
                or policy.keys() - required - {'readers', 'writers'}
                or policy['layer'] not in LAYERS or not _valid(policy['actor'], _ACTOR)
                or not all(_valid(policy[k], _SLUG) for k in ('workspace', 'group'))):
            raise PermissionError('invalid layer policy')
        self.actor = policy['actor']
        self.kind = policy['layer']
        self.readers = _grant(policy.get('readers', []))
        self.writers = _grant(policy.get('writers', []))
        self.namespace = f"layers/{self.kind}/{policy['group']}"
        if self.kind == 'agent':
            if (self.readers | self.writers) - {self.actor}:
                raise PermissionError('agent memory cannot be shared')
            self.namespace += '/' + self.actor
        self.workspace = policy['workspace']
        self._endpoint = policy['endpoint']
        self._env = env

    def _client(self, text, *, write):
        if self.actor not in (self.writers if write else self.readers):
            raise PermissionError('layer access denied')
        if not _safe(text):
            raise ValueError('unsafe or invalid input')
        return AuthorityClient(self._endpoint, self.namespace, self.workspace,
                               self._env.get('LAYER_READ_TOKEN'),
                               self._env.get('LAYER_WRITE_TOKEN') if write else None)

    def _project(self, row, *, creating=False):
        # A working record is invisible until the retention mutation advances it.
        revision = 2 if self.kind == 'working' and not creating else 1
        if (not isinstance(row, dict) or row.get('namespace') != self.namespace
                or row.get('workspace') != self.workspace or row.get('category') != self.kind
                or row.get('status') != 'active' or type(row.get('revision')) is not int
                or row['revision'] != revision or not _valid(row.get('id'), r'[0-9a-f]{32}')
                or not _safe(row.get('content')) or not isinstance(row.get('source'), str)):
            return None
        match = re.fullmatch(rf'layer-v1:({_ACTOR}):([0-9]{{10}}):(0|[0-9]{{10}})', row['source'])
        if not match or match[1] not in self.writers:
            return None
        created, expires = int(match[2]), int(match[3])
        now = _now()
        if created > now:
            return None
        if self.kind == 'working':
            if not now < expires <= created + 86400:
                return None
        elif expires:
            return None
        return dict(namespace=self.namespace, workspace=self.workspace, layer=self.kind,
                    id=row['id'], revision=row['revision'], content=row['content'],
                    author=match[1], created_at=created, expires_at=expires or None)

    def search(self, query):
        client = self._client(query, write=False)
        client.health()  # Ordinary hybrid reads do not preflight scope themselves.
        results = client.search_hybrid(query).get('results')
        if not isinstance(results, list):
            raise AuthorityClientError('invalid search response')
        return [record for row in results if (record := self._project(row))]

    def remember(self, content, *, ttl=None):
        client = self._client(content, write=True)
        created = _now()
        if self.kind == 'working':
            if type(ttl) is not int or not 1 <= ttl <= 86400:
                raise ValueError('working memory requires a TTL of 1 to 86400 seconds')
        elif ttl is not None:
            raise ValueError('only working memory takes a TTL')
        expires = created + ttl if ttl else 0
        source = f'layer-v1:{self.actor}:{created}:{expires}'
        row = client.remember(content, source, category=self.kind)
        receipt = self._project(row, creating=True)
        if not receipt or row['source'] != source or receipt.pop('content') != content:
            raise AuthorityClientError('unconfirmed layer write')
        if expires:
            deadline = datetime.fromtimestamp(expires, timezone.utc).isoformat().replace('+00:00', 'Z')
            ack = client.set_retention(receipt['id'], expires_at=deadline, expected_revision=1)
            if (ack.get('id') != receipt['id'] or ack.get('expires_at') != deadline
                    or type(ack.get('revision')) is not int or ack['revision'] != 2):
                raise AuthorityClientError('unconfirmed working retention')
            receipt['revision'] = 2
        return receipt


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate policy field')
    return result


def _load_policy(path):
    if not path or not os.path.isabs(path):
        raise PermissionError('absolute policy path required')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding='utf-8') as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.geteuid())
                or info.st_mode & 0o077 or info.st_size > 65536):
            raise PermissionError('private policy required')
        return json.loads(stream.read(65537), object_pairs_hook=_unique)


def main(argv=None):
    parser = argparse.ArgumentParser(description='One layer via LAYER_POLICY; input from stdin.')
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('search', help='query one scope')
    write = actions.add_parser('remember', help='store one reviewed note', allow_abbrev=False)
    write.add_argument('--apply', action='store_true', required=True)
    write.add_argument('--ttl', type=int, help='seconds; required only for working notes')
    args = parser.parse_args(argv)
    try:
        layer = Layer(_load_policy(os.environ.get('LAYER_POLICY')), os.environ)
        text = sys.stdin.read(4098).removesuffix('\n')
        if args.action == 'search':
            result = layer.search(text)
        else:
            result = layer.remember(text, ttl=args.ttl)
    except (AuthorityClientError, OSError, ValueError, RecursionError):
        print('Layer request denied or unconfirmed. Inspect before retrying a write.', file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
