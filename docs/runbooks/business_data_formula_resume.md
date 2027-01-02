# Resume after a canonical formula epoch update

Ordinary `business_data_maintenance_pause.py resume` still requires the original
unit configuration. An installed finished-snapshot service whose formula pin
changed intentionally cannot satisfy that exact-prior proof. Do not edit its
pause baseline, revert a deployed artifact, reset the owner or use allow-drift.

`apps/business_data_formula_resume.py` supplies one separate, explicit target
authority. It **does not install or edit units**, reload systemd, edit the formula
contract, change schedule/owner policy, run a data cycle or finish a deployment.
It restores the original timer enabled/active pairs and releases the same held
barrier only after its exact target is independently proven. Receipt fields are
`exact_target_state_restored=true`, `exact_prior_state_restored=false`.

## Complaints timer dependency change (0248)

For a completed deployment that removes the HTTP dependency from the complaints
tick, preview the separate target explicitly. Use the final installed SHA, the
completed deployment operation and the original maintenance window. Store the
full JSON privately (mode 0600), verify its fingerprint and review every delta.

```sh
python3 apps/business_data_formula_resume.py preview \
  --target complaints_http_dependency_removal \
  --runtime-dir "$runtime" --app-dir "$app" --env-file "$env_file" \
  --operation-id "$operation" --window-id "$window" --expected-sha "$sha"
```

The target accepts the two reviewed SHA-256 fragment hashes, the packaged and
installed file, the original aggregate and canonical loaded ExecStart. It requires
empty drop-ins, a loaded network dependency, removal of the registry dependency
from both After and Wants, and NeedDaemonReload=no. New baselines retain both
loaded dependency sets. For older baselines the prior directives are bound by
the reviewed pre-change fragment digest. Their post-change After set must match
the verified systemd installation: `-.mount`, `basic.target`, `network.target`,
`sysinit.target`, `system.slice` and `systemd-journald.socket`.
Loading the complaints timer can add its name to the service's live After set
while the original timers are being restored. For that extra entry the verifier
checks the timer's pinned installed and packaged bytes, exact fragment path,
empty drop-ins, loaded state, aggregate digest and sole Triggers service in both
snapshots. The reviewed ordering and plan fingerprint stay stable. The receipt's
unit snapshot records the full live After set. An ordering entry recorded in
the original baseline still has to be present.
The plan also verifies the original or independently proven
formula pin and its live source hashes. When both units differ, the preceding
private deployment claim must link this operation to the same window, original
baseline, previously completed SHA, exact formula delta and live source hashes.
The reviewed plan retains the predecessor operation, SHA and plan fingerprint.
All other units, timer pairs, raw controls,
owner, activity and admission checks use the normal exact target procedure.

Only after the owner authorizes release of this window, run the same CLI with
`apply`, the same identity arguments and target, plus `--reviewed-plan`,
`--expected-fingerprint`, `--actor` and `--reason`. Read back the receipt and
original timer pairs. An interrupted apply resumes with precisely that same
plan and operation. Repeat after release returns the saved dated receipt.
The release train can validate and retain this proof for a later held deployment
without restoring timers. At the next mutation boundary it rechecks the same
prepared claim against the installed revision. Preview and deployment keep the
business write barrier held.

The runtime retains each claim in a private operation-specific file. The
legacy singleton remains readable by older release runners. If the owner write
or acknowledgement is interrupted, read the owner and retry only the same
operation. A prepared cancellation records its reviewed fingerprint before
setting the terminal marker. Retry an interrupted cancellation with the same
fingerprint. A cancelled prepared operation cannot start. Its predecessor is
the installed owner only when the retained claim and a new read of the installed
SHA, artifacts, baseline and barrier prove it. An already-started deployment
continues to require its own recovery procedure.

A subsequent independent pause starts with its own unchanged baseline. Its
first claim archives the previous window's verified singleton before advancing
the owner. A staged successor without a durable owner in that singleton requires the exact released
predecessor plan. Operation-specific proofs and cancellation records remain
bound to their original window.

## Required proof

- Existing canonical deploy owner is `complete`, with the exact operation,
  window, original baseline fingerprint and expected 40-character SHA. Owner
  schema remains unchanged. Missing, prepared, unfinished or foreign owners fail.
- App `.wb-core-runtime-sha` and `.wb-core-deploy.json` prove the same completed
  SHA; the saved active Europe target binds that app, runtime and managed unit
  directory. Registry service is loaded/active with a positive MainPID.
- Current native history contract has a valid formula epoch computed from its
  full hash map; every named actual formula source file passes its saved hash.
- Only `wb-core-web-vitrina-finished-snapshot.service` may differ. Its installed
  fragment is byte-for-byte the canonical artifact in that completed deploy.
  Loaded ExecStart static command has exactly one literal formula-epoch replacement. All other
  loaded configuration properties, fragment and drop-in paths remain exact.
- Reverse exactly that one pin in installed bytes. Hash the reconstructed
  fragment plus **all actual unchanged drop-ins in their loaded order** and
  paths, using native SystemdClient's serialization. That aggregate must equal
  the original baseline UnitContentDigest; actual after bytes must also equal
  the current loaded aggregate. This rejects any additional artifact edit even
  when installed bytes match a newly changed canonical artifact.
- All other unit configurations and raw controls remain unchanged. Service
  enabled/activity pairs match the saved drained hold; timer pairs are initially
  disabled/inactive, then must match their exact original pairs. Admission,
  authenticated activity coverage, jobs, processes and services must prove idle.

Evidence reads are bounded regular files without symlinks (including parent
paths). No missing input, timeout, unknown response, caller success flag or
synthetic substitute grants authority. A drifted or unverifiable proof leaves
the barrier held and requires exact same-operation status/readback.

Loaded configuration comparison parses the COMPLETE native serialization.
ExecStart preserves ordered `path`, `argv[]`, `ignore_errors`; only recognized
`start_time`, `stop_time`, `pid`, `code`, `status` execution tails are separated.
Only the original pre-pause baseline may retain a canonical running tail:
positive bounded PID, valid UTC start, stop `n/a`, code `(null)`, status `0/0`.
This bounded subtype requires `is_active=ActiveState=activating`, `LoadState=loaded`,
`SubState=start`, the same positive MainPID and ExecMainStartTimestamp, and
ExecMainCode/ExecMainStatus both `0` in that original observation. Pause must
already have drained that invocation; the saved hold and fresh current service
enabled/activity pairs must still match, with no live MainPID, jobs or writers.
Recognizing that historical tail does not authorize a currently running service
or recreate its old activity state. Current, held, and committed comparisons
remain strict; a running tail with contradictory idle/MainPID0 fields refuses.
Reset and terminated tails remain supported;
mixed or partial running/reset tails refuse. No baseline field is rewritten.
Recorded execution PID/time is not current liveness proof: current MainPID,
service state, processes and authenticated admission still prove idle. Timers preserve
ordered exact OnCalendar (including timezone) or known On*USec interval operands;
only recognized `next_elapse` is separated. Valid UTC timestamps/durations,
execution numbers and context-bound running/terminated/reset states are checked. This narrow grammar
does not support arbitrary systemd serializations: unknown/partial/duplicate
records, extra fields/tokens, delimiter/control injection, invalid values or
missing-versus-empty config evidence fail closed, even when raw strings match.
Every foreign unit still needs the SAME valid UnitContentDigest, fragment path,
drop-ins and all other loaded configuration. No digest fallback or recursive
normalization. Original raw baseline/fingerprint and final raw receipt remain
unchanged; volatile fields do not enter delta/authority equality. The committed
receipt uses this SAME strict comparison when the timer deadline advances.

The supported calendar subset is deliberately bounded: `*-*-*` or a valid
literal ISO date, three hour/minute/second components with valid ranges, ordered
unique two-digit lists or `*`, and the observed normalized hour interval form.
Only no timezone, UTC, Europe/Moscow, Asia/Yekaterinburg or Asia/Tbilisi is accepted. Other
calendar forms need a separate reviewed extension. Duration tokens have bounded
integer/fraction lengths, native ordered units and an exact sum below the uint64
infinity sentinel; sub-microsecond values, numeric/aggregate overflow and malformed
dates/time ranges fail closed. This checks BOTH static intervals and volatile
deadlines and never rewrites the static operand into an equivalent schedule.

## Review, apply, recover

Use the existing maintenance pause and completed canonical deploy first. This
feature is an explicit release prerequisite; it does not perform either step.
The prerequisite itself changes no unit or formula contract and can therefore
be deployed with the old ordinary exact resume before the formula-changing
release. Root reviews the change before any production use.

### One bounded recovery when the formula-changing deploy is already held

If the completed original deploy changed the formula pin and its older resume
tool rejects ONLY the recognized runtime tails above, or the exact guarded buyer
completion described below, another canonical deploy
claim cannot pass the original baseline. Do not reset claim or rewrite baseline.
Root may authorize a private recovery ONLY after independent review and trusted
Gate PASS of the exact fix. This is no generic force/fallback command.

The same private candidate procedure applies to a restoring
`complaints_http_dependency_removal` operation on installed revision
`bc8e625010b9669863e0b0abe6d37b209f0673df` when the only ordering difference is
the proven complaints timer described above. Read back the existing transition
and original reviewed plan, then continue the same operation. Check the retained
receipt, the released barrier and every original timer pair on the host.

The only additional service-state case is the canonical buyer collector which
was `static/failed` (exit-code/status 1) in the original hold, then completed as
`static/inactive/dead`, PID 0, exited 0/success because its restored original
enabled/active timer launched the native CLI while the original barrier was
still restoring. The CLI guard prints `skipped_maintenance` before calling main
or constructing a runtime. This does not restore the historical failed state.
Preview and prepared transitions still refuse this difference; only recovery of
the already durable same-plan restoring/committed operation can prove it.

The recovery independently pins the installed buyer CLI, procedure admission
and barrier source bytes to reviewed base 678f6130fc6d3f86ee9a29562f29dc5284f468e3.
The addressed FBO release updates only the exact admission-source hash for its
reviewed optional `held_fbo_activation` lease. That constructor branch defaults
to false and requires a typed activation owner; ordinary `guarded_cli` and
`admitted_write` remain unchanged. Tests prove neither the initial guard nor
the post-lock recheck can request that owner. Exact source equality remains
mandatory; CLI/barrier hashes and all journal/configuration evidence are unchanged.
It retains exact configuration/digests, original timer target, unchanged raw
controls, completed owner/runtime/formula authority and original window/baseline.
A fresh bounded native journal read must prove one complete start/guarded-skip/
deactivate/finish invocation, with current boot, unit, InvocationID, PID and
start/stop interval matching live systemd and LastTriggerUSec. No caller flag or
saved PID grants this exception. Missing, duplicate, malformed, foreign,
oversized, timed-out or changing native evidence refuses without retry.
Each native transport is limited to five seconds and 64 KiB. After reading the
journal, a fresh nonrecursive native readback rechecks controls, admission,
jobs/processes/live services and unit pairs/configuration before advancing.
If the canonical ExecStart execution tail is exactly the fully reset native
shape (`n/a`, `n/a`, PID 0, `(null)`, `0/0`), a separate bounded native read must
provide positive ExecMainPID, valid ordered ExecMainStartTimestamp and
ExecMainExitTimestamp, and current InvocationID. Start matches the existing
live start and timer trigger; start/exit match the complete journal boundaries.
After the journal and fresh idle/control readback, these fields are re-read and
must remain exact. Partial/malformed resets never use this branch. Receipt provenance is
the same terminal PID/start/stop/events whether ExecStart retains or resets its
volatile tail; no stored PID or caller-supplied witness supplies authority.

The existing receipt schema adds `guarded_service_completions`: original and
observed pairs, `original_service_pair_restored=false`, complete dated native
provenance and same plan/window/baseline/owner SHA bindings. Exact target means
the original timer/configuration target plus this explicitly proven disposition;
it never means the old failed service pair was recreated. Before release the
fresh proof must equal the committed provenance. JSON key order is irrelevant;
duplicate JSON keys refuse. A crash after commit can continue without repeating
timer commands only while the same invocation is still current. A later timer
invocation refuses the retained receipt; this narrow fix does not refresh or
replace a committed/retained receipt. Root must separately review that case.
Ordinary exact-prior pause/resume/direct release remain strict for all services.

The same proof now admits exactly three additional guarded services from reviewed
installed base `678f6130fc6d3f86ee9a29562f29dc5284f468e3`: Feedbacks Auto Complaints
Due Tick, Health Candidate and Health Confirmation. Each has a fixed canonical
unit, argv, description and CLI source hash; the shared default admission/barrier
hashes are pinned to that base. Buyer wrappers and proof schema remain compatible.
This is not a generic failed-service exception. Each original timer must itself
be enabled/active and restored; the original service must be static/failed with
exit-code 1, followed by a separately proven guarded static/inactive success.
Closure Retry remains excluded, including an originally disabled/inactive timer.
The original plan, baseline, completed deploy owner and installed files are never
rewritten. Multiple completions are accumulated independently; subsequent fresh
readbacks cannot erase earlier proofs, and an earlier invocation changing during
another service's proof refuses before any receipt is accepted.

The journaled runtime keeps these timer entrypoints byte-identical. Its source
proof binds the reviewed admission, journal and journal writer files together.
The older installation retains its original exact source-hash receipt. For an
admitted CLI the journal records its result. A timer denied during maintenance
has only the ordinary systemd start/skip/deactivate/finish evidence.

The rating-history release retains the previous journaled admission hash and
adds only the exact reviewed admission source with its default-false
`held_rating_history` lease. The registered rating owner must hold the actual
window/restore/barrier locks; ordinary timer guards cannot request it. Both
ordinary precheck and post-lock checks are regression-tested. The existing
legacy admission hash and other guarded source pins remain unchanged.

Complaints has explicit runtime argv. Health omits it, so its stronger no-effects
argument also uses the pinned CLI control flow: before `_execute_health_tick`,
environment/cookie loading and runtime construction only read/compute; once its
body starts, failures (including MaintenanceAdmissionBlocked) are caught and emit
a distinct health terminal receipt. Exact four journal events with only the
ordinary guarded-skip JSON and successful exit therefore cannot be a health
failure after effects, even with an environment override. No secret environment
transport, service rewrite or fabricated guard witness is introduced. Tests cover
both health phases, body failure versus guard skip, all three units, independent
multiunit provenance and earlier-invocation drift. The bounded native journal and
post-journal idle/configuration checks remain mandatory for every unit.

The same bounded recovery includes the scheduled Change Registry observer in
installed base `7fd8f49b955d99e613bc2ce64d46cfadc7a0b322`. Its canonical unit
uses a relative script path and explicit runtime. The loaded fragment must be
canonical without drop-ins and the live working directory must equal the
installed app both before and after the journal check. The pinned default guard
denies admission before argument parsing, environment loading or a scan.
Only the scheduled systemd invocation with the exact environment file argument,
source hashes and four native events ending in a successful maintenance skip
qualifies. Neither an activation scan nor a scan result qualifies. All existing
owner, timer, barrier, terminal, invocation and fresh readback proofs apply.

Use a full isolated verified candidate tree whose exact base equals the actual
installed runtime SHA. Its ONLY differences are these four reviewed paths:
`packages/application/business_data_formula_resume.py`,
`apps/business_data_formula_resume_smoke.py`, this runbook, and
`docs/runbooks/business_data_cycle_deploy_protection.md`. Retain private full Git
identity, candidate/archive/file manifests and actual installed source hashes.
Independently prove every other applicable candidate runtime source equals the
installed source and that the installed app is unchanged before/after recovery.
No extra/untracked executable shadow files or symlink source paths are allowed.
Do not copy candidate files into the installed app or mutate production business
databases, formula files, units, controls, owner or baseline. Only the existing
resume timer/barrier/private transition actions are authorized; no new cycle.

The unchanged CLI runs from that FULL private tree in isolated Python mode
(`-I`), with canonical package imports and no PYTHONPATH/alias overlay. Prove all
apps/packages import origins/hashes belong to that reviewed tree; native barrier
and wakeup must resolve the SAME canonical formula module object as the CLI.
`--app-dir` remains the actual installed app, which _authority reads independently
with the original completed deploy owner, expected SHA, window, original baseline,
installed artifact and native formula hashes. Explicit runtime/env/systemd paths
remain actual native authority, never candidate fixture defaults. The candidate
must never impersonate the installed app or supply replacement runtime metadata.
For a window still held before its first apply, save the exact preview privately
and review its fingerprint and full evidence. For an existing restoring
transition, read its status and compare the original private plan and actor to the
persisted record. Continue with that plan, fingerprint, actor and operation ID.
Submit one apply and read back the same operation after any uncertain result.
Further attempts with the private recovery use the same reviewed candidate. Saved
committed/released schemas remain compatible with the original installed helper
and native wakeup; no fresh candidate receipt format is invented. After proven
resume, a fresh native pause/window and ordinary canonical release can deploy the
fix. No new deploy claim is attempted under the blocked original window, and
canonical deploy guards remain intact.

Preview/status never provision transition records or submit timer commands.
Preview takes `--runtime-dir`, `--app-dir`, `--env-file`, `--operation-id` (the
exact deploy owner operation), `--window-id`, `--expected-sha`. Save the emitted
plan in a private regular file (`umask 077`) and inspect its full fingerprint,
before/after contents, exact owner/runtime bindings and original baseline.

Apply takes the same identity plus `--reviewed-plan`, `--expected-fingerprint`,
`--actor`, `--reason`. It acquires the existing restore lock, independently
rebuilds preview before the first intent, and records the immutable reviewed plan
under `.business-data-formula-resume/<operation-id>.json`. Phases are prepared →
restoring → committed → released. Full prepared proof and committed receipt are
also preserved in the private append-only audit. Original pause baseline is never
replaced. Ordinary resume/direct exact-prior barrier release reject any partial
formula transition; their original configuration guard stays strict.

Each timer command is preceded and followed by live configuration, ownership,
formula, control and activity checks. A lost/ambiguous timer response stops the
attempt. Recovery reads the same plan and actual timer pair; an already observed
enable/start/disable/stop is not repeated. The typed barrier release reads the
committed record and independently verifies live proof again under the existing
barrier lock. It releases last. Missing or released barriers cannot authorize
completion of an uncommitted transition.

After fresh committed proof and before release, apply retains that exact receipt
as the original pause's `restore_readback`. Its baseline and phase stay unchanged.
The typed release independently requires the retained receipt to match before it
arms debt or opens admission. This ordering makes native wakeup authority durable
even when the process crashes immediately after barrier release, before metadata
bookkeeping. Same-operation recovery preserves the already retained receipt.

After a crash at final release, recover the same reviewed plan: verify the actual
original typed barrier release (operation/window/baseline/plan and exact receipt
readback fingerprint), then finish durable bookkeeping. This historical path
does not inspect current idle, timers, runtime SHA or services: lawful work may
already have started after admission opened. It performs no timer, deploy,
barrier or wakeup action. The archived original release proof is retained in the
released transition alongside its dated receipt.

A completed repeated apply returns that saved dated receipt through read-only
historical validation, including after a later lawful window/deploy/activity.
It is no new live-restoration claim and changes no timer/control/state record.
It does not rearm missed-slot debt or submit a cycle. Until bookkeeping becomes
released, new pause/preflight are blocked before and under the restore lock;
native barrier acquire is also guarded under its lock, preventing any new
maintenance window from replacing the sole original barrier proof during this
gap. Thus a crash after pause-restored but before transition-released remains
recoverable without replacing the immutable original baseline.

The validated typed release retains the existing native missed-slot wakeup:
same window/baseline/operation/receipt binding, original enabled/active warehouse
owner and current raw feature readiness. Its existing 7200-second remaining-time
boundary, accepted-slot guard, one-submit transport and subsequent-slot semantics
are unchanged. No fake exact-prior flag is passed to ordinary wakeup authority.

## Offline evidence

`apps/business_data_formula_resume_smoke.py` uses temporary synthetic files and
fake command responses with **real SystemdClient content hashing**, native
pause/deploy-owner/barrier APIs and the actual canonical artifact/formula path
set. It tests exact restore, immutable baseline, read-only repeat, ordinary guard,
foreign edits/drop-ins/loaded commands, invalid owner/SHA/metadata/source hashes,
symlinks, unknown/timeout, before/after action drift, forged release and crashes
through release. Typed wakeup tests cover exact7200 seconds versus one microsecond
later, native dispatch immediately after a release crash without bookkeeping,
and no rearm on recovery. Further regressions cover running jobs/new runtime
after release, the pause-restored bookkeeping gap and in-lock new-pause race,
foreign release/readback identities, and historical read-only repeat after a new
window with an active deploy. No production, SSH, external API or real systemd
command is involved.
