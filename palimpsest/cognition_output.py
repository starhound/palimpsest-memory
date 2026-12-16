"""Public cognition response shapes. Internal diagnostics are never pass-through."""


def _fields(names="", **nested):
    return dict.fromkeys(names.split()) | nested


_REF = _fields("id revision")
_FACT = _fields("key revision valid_from valid_to known_from known_to", value=_REF)
_EVENT = _fields("episode_key sequence", event=_REF, ref=_REF)
_PAIR = _fields(
    "relation similarity merge_safe",
    a=_REF,
    b=_REF,
    reasons=[None],
    discriminative=_fields(
        polarity=_fields("a b"),
        **{
            prefix + side: [None]
            for side in ("a", "b")
            for prefix in ("only_", "dates_only_", "versions_only_", "numbers_only_")
        },
    ),
)
_UNIT = _fields(
    "level id revision episode_key project_key state started_at ended_at event_count "
    "episode_count summary summary_truncated citations_truncated evidence_truncated",
    citations=[_REF],
    episodes=[_fields("id revision state")],
    evidence=[_fields("excerpt excerpt_verbatim excerpt_truncated", ref=_REF)],
    interference=[_PAIR],
    project_key_conflict=[None],
    superseded=[_fields("reason", ref=_REF, superseded_by=_REF)],
)
_STEP = _fields("id text")
_PROC = _fields(
    refs=[_REF],
    preconditions=dict,
    steps=[_STEP],
    alternatives=[_fields("id", steps=[_STEP], on_primary_failure=[None])],
)
_OBS = _fields(
    "attempt_id branch_id outcome failure_code resolves kind",
    context=dict,
    trace=[None],
    refs=[_REF],
)
_BRANCH = _fields(
    "branch_id kind retry_warning_count triggered_by_count",
    observations=[_OBS],
    triggered_by=[None],
    retry_warnings=[_fields("attempt_id failure_code")],
    score=_fields("support successes failures success_rate failure_rate"),
)
_CHANNELS = "lexical temporal semantic practice episodes"
_ITEMS = _fields(refs=[_REF], items=[_fields("id revision content")])
_PUBLIC = {
    "bind": _fields(refs=[_REF]),
    "refs": _fields(refs=[_REF]),
    "forget": _fields("status"),
    "timeline.put": _fields("ok revision"),
    "timeline.retract": _fields("ok"),
    "timeline.query": _fields(facts=[_FACT]),
    "timeline.range": _fields(facts=[_FACT]),
    "episodes.event_append": _fields(
        appended=[_EVENT], existing=[_EVENT], counts=_fields("appended existing")
    ),
    "episodes.rebuild": _fields(
        counts=_fields("episodes_built episodes_pruned projects_built projects_pruned")
    ),
    "episodes.recall": _fields(units=[_UNIT]),
    "episodes.separate": _fields("threshold", pairs=[_PAIR]),
    "practice.put_procedure": _fields("status code"),
    "practice.record_outcome": _fields("status code"),
    "practice.get_procedure": _fields("status code", procedure=_PROC),
    "practice.get_outcome": _fields("status code", observation=_OBS),
    "practice.assess": _fields(
        "status code preconditions_met assessment_basis", branches=[_BRANCH]
    ),
    "token.index": _fields(
        indexed=[_fields("tokens bytes", ref=_REF)],
        unchanged=[_REF],
        rejected=[_fields("reason", ref=_REF)],
    ),
    "token.search": _fields(
        "abstained",
        results=[
            _fields(
                "score semantic_cos", ref=_REF, matches=[_fields("query_token doc_token similarity")]
            )
        ]
    ),
    "retrieve": _fields(
        "query_class timed_out",
        **_ITEMS,
        weights=_fields(_CHANNELS),
        routes=[None],
        timeouts=[None],
        evidence=dict.fromkeys(_CHANNELS.split(), [_REF]),
    ),
    "feedback": _fields("changed"),
    "undo": _fields("changed"),
    "transition": _fields("changed"),
    "prefetch": _ITEMS,
}


def _project(value, shape):
    if isinstance(shape, list) and isinstance(value, list):
        return [_project(item, shape[0]) for item in value]
    if isinstance(shape, dict) and isinstance(value, dict):
        return {
            key: _project(value[key], child)
            for key, child in shape.items()
            if key in value
        }
    if shape is None and type(value) in (str, int, float, bool, type(None)):
        return value
    # User-defined exact-context facts are the sole dynamic string maps.
    if (
        shape is dict
        and isinstance(value, dict)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())
    ):
        return dict(value)
    raise ValueError("unexpected cognition result shape")


def public_result(operation, result):
    return _project(result, _PUBLIC[operation])


# Host responses intentionally omit raw procedure contexts, attempt and
# branch IDs, token matches, administrative evidence and hidden diagnostics.
_HOST_OBSERVATION = _fields('kind outcome', refs=[_REF])
_HOST = {
    'timeline.query': _fields(facts=[_FACT]),
    'timeline.range': _fields(facts=[_FACT]),
    'episodes.recall': _fields(units=[_fields(
        'level state started_at ended_at summary summary_truncated', citations=[_REF],
    )]),
    'episodes.separate': _fields(pairs=[_fields('relation similarity merge_safe', a=_REF, b=_REF)]),
    'practice.get_procedure': _fields('status code', procedure=_fields(
        refs=[_REF], steps=[_fields('text')], alternatives=[_fields(steps=[_fields('text')])],
    )),
    'practice.get_outcome': _fields('status code', observation=_HOST_OBSERVATION),
    'practice.assess': _fields('status code preconditions_met assessment_basis', branches=[_fields(
        'kind retry_warning_count', observations=[_HOST_OBSERVATION],
        score=_fields('support successes failures success_rate failure_rate'),
    )]),
    'retrieve': _fields('query_class timed_out', **_ITEMS, routes=[None],
                        weights=_fields(_CHANNELS), evidence=dict.fromkeys(_CHANNELS.split(), [_REF])),
    'prefetch': _ITEMS,
    'token.search': _fields('abstained', results=[_fields('score', ref=_REF)]),
}


def bridge_result(operation, value, expected):
    """Whitelist the projection and withhold any result with an unpinned ref."""
    result = _project(value, _HOST[operation])

    def verify(node):
        if isinstance(node, dict):
            if 'id' in node or 'revision' in node and 'key' not in node:
                if {k: node.get(k) for k in ('id', 'revision')} not in expected:
                    raise ValueError('unbound evidence')
            for child in node.values():
                verify(child)
        elif isinstance(node, list):
            for child in node:
                verify(child)

    verify(result)
    return result
