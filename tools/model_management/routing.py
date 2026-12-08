"""Resolve an ordered policy to a local deployment without loading a model."""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path


class RoutingError(ValueError):
    pass


def fingerprint(value):
    data = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


@dataclass(frozen=True)
class Task:
    kind: str
    mode: str
    source_ref: str
    language: str = 'unknown'


@dataclass(frozen=True)
class Plan:
    model_id: str
    model: dict
    deployment: dict
    policy_version: str
    policy_sha256: str
    reason: str
    skipped: tuple


def choose(task, catalog, policy, deployments, available_mib):
    """Unverified catalog entries and remote deployments cannot satisfy a route."""
    if any(v.get('schema_version') != 1 for v in (catalog, policy, deployments)):
        raise RoutingError('Unsupported catalog, policy or deployment schema')
    if policy.get('task') != task.kind or policy.get('local_only') is not True:
        raise RoutingError('Expected an explicitly local policy for this task')
    profile = policy.get('modes', {}).get(task.mode)
    if not profile:
        raise RoutingError('Task mode is not enabled')
    if task.language not in profile.get('accepted_language_evidence', ['unknown']):
        raise RoutingError('Language routing is not enabled for this request')
    ordered = profile.get('language_routes', {}).get(task.language, profile['candidates'])
    skipped = []
    for model_id in ordered:
        model = catalog['models'].get(model_id)
        if not model or task.kind not in model.get('tasks', ()):
            raise RoutingError(f'Policy references an incompatible model: {model_id}')
        deployment = deployments['models'].get(model_id, {})
        if (deployment.get('status') not in profile['eligible_statuses']
                or deployment.get('execution') != 'local_subprocess'):
            skipped.append((model_id, 'no_eligible_local_deployment'))
            continue
        if available_mib < profile['min_available_mib']:
            skipped.append((model_id, 'insufficient_available_memory'))
            continue
        return Plan(model_id, model, deployment, policy['version'], fingerprint(policy),
                    f'{task.mode}: first eligible configured candidate', tuple(skipped))
    reasons = ', '.join(reason for _, reason in skipped) or 'no_candidate'
    raise RoutingError('No eligible local model: ' + reasons)
