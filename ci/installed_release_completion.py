"""One-shot finish for a proven installed release with an exact reviewed profile."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from ci import post_merge_release_recovery as r


def stable_state(state):
    live = dict(state['live'])
    owner = live.pop('owner')
    live['owner_identity'] = {key: owner[key] for key in ('operation_id', 'expected_sha', 'window_id', 'baseline_fingerprint')}
    return dict(runtime=state['runtime'], live=live)


def fingerprint(preview):
    return r.digest(r.canonical_bytes({key: value for key, value in preview.items() if key != 'preview_fingerprint'}))


@dataclass(frozen=True)
class InstalledRelease:
    release_run: int
    source: dict
    started_fingerprint: str
    stages: list
    context: dict
    read_state: Callable
    evidence: Callable
    fresh_claim_required: bool = False

    def require(self, condition, reason):
        if not condition:
            raise r.RecoveryError(f"pr{self.source['pull_request']}-{reason}")

    def completion_receipt(self, operation, preview_fingerprint, final, runner):
        return dict(schema=r.RECOVERY_SCHEMA, state='complete', operation_id=operation, source=self.source,
            **self.context, preview_fingerprint=preview_fingerprint, deployed_sha=self.source['merge_sha'],
            completed_stages=self.stages, final_readback=final, runner=runner)

    def preview(self, client, target, proof):
        runner = r.prove_repo_only_descendant(client, self.source)
        state = self.read_state(target)
        self.require(state['live']['owner']['phase'] == 'mutation_started', 'initial-owner-not-started')
        value = dict(schema=r.RECOVERY_SCHEMA, mode='preview', state='reviewable', release_run_id=self.release_run,
            operation_id=r.recovery_operation_id(self.release_run, self.source), source=self.source, **self.context,
            failure=proof['failure'], runner=runner, prestate=state, stages=self.stages,
            forbidden_stages=['merge', 'sync', 'metadata-cas', 'restart', 'activation', 'business-write', 'owner-switch', 'resume'])
        value['preview_fingerprint'] = fingerprint(value)
        return value

    def run(self, client, target, mode, fingerprint_value=None):
        existing_only = self.fresh_claim_required and mode == 'readback'
        self.require(existing_only or mode in {'preview', 'apply'}, 'mode')
        proof = self.evidence(client)
        pr = self.source['pull_request']
        operation = r.recovery_operation_id(self.release_run, self.source)
        claims = r._matching_comments(client, pr, r._claim_marker(operation))
        receipts = r._matching_comments(client, pr, r._receipt_marker(operation))
        intent_marker = r._phase_marker(operation, 'native-owner-finish')
        intents = r._matching_comments(client, pr, intent_marker)
        if existing_only:
            self.require(bool(claims), 'observed-claim-missing')
            mode = 'apply'
        if not claims:
            self.require(not receipts and not intents, 'orphan-receipt-or-intent')
            value = self.preview(client, target, proof)
            if mode == 'preview':
                return value
            self.require(value['preview_fingerprint'] == fingerprint_value, 'preview-fingerprint')
            claim = dict(schema=r.RECOVERY_SCHEMA, state='claimed', operation_id=operation,
                source=self.source, preview_fingerprint=fingerprint_value, preview=value)
            r._publish_once(client, pr, r._claim_marker(operation), claim, require_new=self.fresh_claim_required)
        else:
            self.require(len(claims) == 1 and claims[0].get('schema') == r.RECOVERY_SCHEMA
                    and claims[0].get('state') == 'claimed' and claims[0].get('source') == self.source
                    and claims[0].get('operation_id') == operation, 'existing-claim')
            claim = claims[0]
            value = claim['preview']
            self.require(value.get('source') == self.source and all(value.get(k) == v for k, v in self.context.items())
                    and value.get('release_run_id') == self.release_run and value.get('operation_id') == operation
                    and fingerprint(value) == value.get('preview_fingerprint') == claim['preview_fingerprint'], 'retained-preview')
            if mode == 'apply':
                self.require(fingerprint_value == claim['preview_fingerprint'], 'existing-fingerprint')
        runner = r.prove_repo_only_descendant(client, self.source)
        self.require(runner == value['runner'], 'runner-drift')
        current = self.read_state(target)
        self.require(stable_state(current) == stable_state(value['prestate']), 'prestate-drift')
        intent = dict(schema=r.RECOVERY_SCHEMA, state='before', operation_id=operation,
            preview_fingerprint=claim['preview_fingerprint'], original_operation_id=self.source['operation_id'],
            expected_sha=self.source['merge_sha'], started_owner_fingerprint=self.started_fingerprint,
            metadata_sha256=value['prestate']['runtime']['metadata_sha256'])
        self.require(intents in ([], [intent]), 'finish-intent-conflict')
        if receipts:
            self.require(intents == [intent] and len(receipts) == 1
                    and current['live']['owner']['phase'] == 'complete'
                    and receipts[0] == self.completion_receipt(operation, claim['preview_fingerprint'], current, runner), 'existing-receipt')
            if mode == 'preview':
                return dict(value, mode='existing-complete-readback-preview', current_owner_phase='complete')
            return dict(receipts[0], fresh_readback=current)
        if mode == 'preview':
            return dict(value, mode='existing-claim-readback-preview', current_owner_phase=current['live']['owner']['phase'])
        # A durable intent permits only this first submit. A crash before submit or
        # lost response with a still-started owner remains readback-only forever.
        if current['live']['owner']['phase'] != 'complete':
            # Even when a stale page omits the intent, a retained claim never
            # grants a second submit under the fresh-claim policy.
            if intents or (self.fresh_claim_required and claims):
                return dict(schema=r.RECOVERY_SCHEMA, state='ambiguous', operation_id=operation,
                    source=self.source, preview_fingerprint=fingerprint_value,
                    reason='existing-finish-intent-readback-only' if intents else 'existing-claim-readback-only',
                    recovery='readback-only')
            r._publish_once(client, pr, intent_marker, intent, require_new=self.fresh_claim_required)
            try:
                r._finish_deploy_protection(target, self.source)
            except Exception:
                settled = self.read_state(target)
                if settled['live']['owner']['phase'] != 'complete':
                    return dict(schema=r.RECOVERY_SCHEMA, state='ambiguous', operation_id=operation,
                        source=self.source, preview_fingerprint=fingerprint_value, reason='native-finish-unconfirmed', recovery='readback-only')
        else:
            self.require(intents == [intent], 'complete-owner-without-finish-intent')
        final = self.read_state(target)
        self.require(final['live']['owner']['phase'] == 'complete'
                and stable_state(final) == stable_state(value['prestate'])
                and r.prove_repo_only_descendant(client, self.source) == runner, 'terminal-readback')
        receipt = self.completion_receipt(operation, fingerprint_value, final, runner)
        r._publish_once(client, pr, r._receipt_marker(operation), receipt)
        return receipt
