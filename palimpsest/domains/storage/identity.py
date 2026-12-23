"""Deployment identity and server-side visibility policy."""
from dataclasses import dataclass

@dataclass(frozen=True)
class Identity:
    agent: str
    deployment: str
    workspace: str

Principal = Identity

class Policy:
    VISIBILITIES={'private','agent','workspace','global'}
    def authorize(self, identity, operation, visibility='global'):
        if visibility not in self.VISIBILITIES: return False
        if operation in {'search','health','inspect','graph'}: return True
        return visibility != 'private' or bool(identity.agent and identity.deployment)
    def can_view(self, identity, row):
        v=row.get('visibility','global')
        if v=='global': return True
        if v=='workspace': return row.get('workspace') in {identity.workspace,'global'}
        if v=='agent': return row.get('source','').startswith(identity.agent+':')
        if v=='private': return row.get('source','').startswith(identity.agent+':')
        return False
