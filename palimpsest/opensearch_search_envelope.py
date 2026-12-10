"""Shared checks for searches that must not accept partial execution."""


def complete_search_execution(response):
    shards = response.get('_shards') if isinstance(response, dict) else None
    return (isinstance(shards, dict) and 'error' not in response
            and response.get('timed_out') is False
            and response.get('terminated_early', False) is False
            and 'failures' not in shards
            and all(type(shards.get(key)) is int for key in ('total', 'successful', 'skipped', 'failed'))
            and shards['total'] >= 1 and shards['successful'] == shards['total']
            # OpenSearch counts can-match skips in both successful and skipped.
            and 0 <= shards['skipped'] <= shards['successful']
            and shards['failed'] == 0)
