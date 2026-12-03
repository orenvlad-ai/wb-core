"""Provenance for the final cleaner check of exact prior pre-sync recoveries."""
from __future__ import annotations

from dataclasses import dataclass

from ci import post_merge_release_recovery as r
from ci import pr1623_presync_recovery as prior

JOB_NAME = 'Proven post-merge deploy-tail recovery'
STEP_NAME = 'Validate evidence and preview or continue only the proven tail'


def require(value, reason):
    if not value:
        raise r.RecoveryError('nested-cleaner-' + reason)


@dataclass
class CleanerCompletionEvidence:
    original_run: int
    run: int
    runner: str
    job: int
    artifact: int
    claim_comment: int
    preview: str
    archive_sha: str
    log_sha: str
    finance_sha: str
    started_owner: str
    adapter_line: int

    @property
    def profile(self):
        return prior.PRESYNC_PROFILES[self.original_run]

    def prove_job(self, raw, gate, job_name):
        profile = self.profile['PROFILE']
        require(gate == profile['gate_run_id'] and job_name == JOB_NAME and r.digest(raw) == self.log_sha, 'job-binding')
        lines = raw.decode().splitlines()
        markers = ('{"status": "skipped_maintenance", "reason": "skipped_maintenance"}',
                   'line 30, in _listener_ready',
                   'RuntimeError: cleaner listener not ready for before_complete',
                   f'line {self.adapter_line}, in deploy_current_checkout',
                   'run_stage("readback",cleaner_precomplete_probe_command,allow_transport_reconciliation=False)',
                   'subprocess.CalledProcessError: Command ')
        positions = [[i for i, line in enumerate(lines) if marker in line] for marker in markers]
        require(all(len(pos) == 1 for pos in positions) and positions == sorted(positions), 'stage-order')
        failure = lines[positions[-1][0]]
        require(all(s in failure for s in ('apps/search_cluster_cleaner_release_probe.py', '--phase before_complete',
                '--expected-sha ' + profile['merge_sha'], profile['operation_id'], 'returned non-zero exit status 1.')),
                'failure-command')
        return dict(stage='cleaner-before-complete-after-skipped-activation', job_name=job_name,
                    job_log_sha256=self.log_sha, exit_status=1)


    def collect(self, client):
        require(client.repository == r.REPOSITORY, 'repository')
        first = prior.evidence(client, release_run_id=self.original_run)
        original = first['original_receipt']
        operation = r.recovery_operation_id(self.original_run, original)
        run = client.get(f'/actions/runs/{self.run}')
        require((run['id'], run['name'], run['path'], run['event'], run['run_attempt'], run['head_sha'],
                 run['head_branch'], run['status'], run['conclusion']) == (self.run, 'Post-merge Release Recovery',
                 '.github/workflows/release-recovery.yml', 'workflow_dispatch', 1, self.runner, 'main', 'completed', 'failure')
                 and all(run[k]['full_name'] == r.REPOSITORY for k in ('repository', 'head_repository')), 'parent-run')
        artifacts = client.get(f'/actions/runs/{self.run}/artifacts?per_page=100')['artifacts']
        require(len(artifacts) == 1, 'artifact-count')
        a = artifacts[0]
        require((a['id'], a['workflow_run']['id'], a['name'], a['expired'], a['digest']) ==
                (self.artifact, self.run, f'release-recovery-{self.original_run}-{self.run}', False, 'sha256:' + self.archive_sha), 'artifact')
        archive = client.request('GET', f'/actions/artifacts/{self.artifact}/zip', raw=True)
        require(r.digest(archive) == self.archive_sha, 'archive-digest')
        files = r._zip_files(archive, 'pr1635-cleaner-parent')
        require(set(files) == {'recovery-receipt.json'}, 'archive-members')
        receipt = r._json_file(files, 'recovery-receipt.json', 'pr1635-cleaner-parent')
        require(receipt == dict(schema=r.RECOVERY_SCHEMA, state='ambiguous', operation_id=operation, source=original,
                preview_fingerprint=self.preview, reason='CalledProcessError', recovery='readback-only; never repeat canonical deploy'), 'receipt')
        marker = r._claim_marker(operation)
        comment = client.get(f'/issues/comments/{self.claim_comment}')
        require(comment['id'] == self.claim_comment and comment['user']['login'] == 'github-actions[bot]'
                and comment['user']['id'] == 41898282 and comment['performed_via_github_app']['slug'] == 'github-actions',
                'claim-author')
        claim = r._comment_payload(comment['body'], marker)
        require(isinstance(claim, dict) and claim['source'] == original and claim['operation_id'] == operation
                and claim['state'] == 'claimed' and claim['preview_fingerprint'] == self.preview
                and r._matching_comments(client, original['pull_request'], marker) == [claim], 'claim')
        self.verify_finance(claim['finance_acceptance'])
        jobs = client.get(f'/actions/runs/{self.run}/jobs?filter=latest&per_page=100')['jobs']
        require(len(jobs) == 1 and (jobs[0]['id'], jobs[0]['name'], jobs[0]['status'], jobs[0]['conclusion'])
                == (self.job, JOB_NAME, 'completed', 'failure') and
                [s['name'] for s in jobs[0]['steps'] if s['conclusion'] == 'failure'] == [STEP_NAME], 'parent-job')
        raw = client.request('GET', f'/actions/jobs/{self.job}/logs', raw=True)
        proof = self.prove_job(raw, original['gate_run_id'], JOB_NAME)
        proof.update(parent_run=self.original_run, failed_recovery=self.run, parent_operation=operation, parent_preview=self.preview,
                     parent_claim_id=self.claim_comment, parent_archive_sha256=self.archive_sha, parent_finance_sha256=self.finance_sha,
                     original_failure=first['failure'])
        return {**first, 'release_run_id': self.run, 'failure': proof}


    def verify_finance(self, state):
        require(r.digest(r.canonical_bytes(state)) == self.finance_sha, 'finance-drift')


    def verify_owner(self, target, *, complete=False):
        hashes = prior.source_proof(release_run_id=self.original_run)
        for path in ('apps/search_cluster_cleaner_release_probe.py', 'apps/change_registry_observer.py'):
            hashes[path] = r.digest(r._git(['show', self.profile['PROFILE']['merge_sha'] + ':' + path]).stdout.encode())
        proof = prior.collect_owner(target, hashes, complete=complete, finishing=not complete, release_run_id=self.original_run)
        owner = proof['owner']
        require(owner['phase'] == 'complete' if complete else owner['phase'] in {'mutation_started','complete'}, 'owner-phase')
        if owner['phase'] == 'mutation_started':
            require(owner['fingerprint'] == self.started_owner, 'started-owner')
        return owner


    def verify_before(self, target, state, started):
        self.verify_finance(state['finance_pilot'])
        require(started and started['quiet'] and not started['baseline_unit_changes'] and
                started['owner']['phase'] == 'mutation_started' and started['owner'] == self.verify_owner(target), 'held-owner')
        prior.storage_preflight(target)


CASES = {case.run: case for case in (
    CleanerCompletionEvidence(
        original_run=45797154129,
        run=45800208191,
        runner='8a795be247f4c1a7650a0a829bc196cb7b47d5e7',
        job=139841167405,
        artifact=15106493486,
        claim_comment=7189225105,
        preview='2633e904b70b2aaa1d5db90181b2970e38a4cb56c0fe4e53c9bb91ffec258130',
        archive_sha='45c7f405e675434e104c22265cea9f5c3552d3c0fddea1268a7d53adb46bc63c',
        log_sha='84dec7e0a8e20f0c1c6a86e6ae40923d6c429ad7f0c1cdd8a4c86dd7648e1630',
        finance_sha='4534efc3b7534b6ab7f0b8f707a0ada63a69da44dd071d12c58d511b0f0ab1d2',
        started_owner='sha256:66899902d573b67ff37f84595404731721358374e727100c2607a00148fad6ef',
        adapter_line=1285,
    ),
    CleanerCompletionEvidence(
        original_run=47056466695,
        run=47058091824,
        runner='9055bd742f253b404ee2bf1c259de7a0c18ed1ac',
        job=144086444899,
        artifact=15696371138,
        claim_comment=7371038720,
        preview='442963a902ce5a659e7f44e7e82423f91364bcd9c32af51f9c09dab5d782ff39',
        archive_sha='cb2469fa188a4e292c26ca5158b449f59eb504ba9a5fc8dbcfd4c6b4c27407d5',
        log_sha='2fe87dc13e5f2352881b1ca61bbb79d9a107598a7b54f28d745d9995d39f387c',
        finance_sha='4534efc3b7534b6ab7f0b8f707a0ada63a69da44dd071d12c58d511b0f0ab1d2',
        started_owner='sha256:b516f294d252a691a3fa88efedd32fa459a8cd9a6276a5c0e1785828c15856d6',
        adapter_line=1286,
    ),
)}
