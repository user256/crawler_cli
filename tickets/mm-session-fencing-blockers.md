# Resumed crawl session fencing: release hold

The #135 events are best-effort observations, not a complete or authenticated
history. Atomic insertion of an event with `crawl_runs.status` would improve
one write boundary but would not make a session exclusive or establish that
all earlier sessions were recorded.

## Evidence in the existing contract

* Both current #135 and crawler master read the run and independently set it to
  `running`; neither conditional transition claims an exclusive generation.
* A resume resets all pending frontier rows for the run to queued. A second
  worker can therefore reset work belonging to an active first worker.
* Existing PostgreSQL workers update run status and frontier state without a
  session token. They acquire fresh pooled connections for operations. A lock
  or session variable used only by a newer worker is invisible to old workers.
* Run status, page/frontier persistence, session observation, output artifact and
  metadata are separate writes. An event can be missing or out of step after a
  crash or failed observation. Existing status is not a lease or proof of a
  fully written output artifact.
* A historic run or a run touched by an old worker can have no events. Absence
  cannot establish that no session occurred. A complete observation pair does
  not exclude an unobserved worker or prove inventory scope.

## Requirements before treating history as complete

1. Define a schema-versioned lease/generation for a run and atomically acquire
   it with the start record and status. Make ownership, expiry, recovery, and
   crash/clock semantics explicit. A timeout alone must not let a still-running
   former owner continue writing.
2. Fence **every** run-affecting write, including status, config, frontier,
   page/inventory, source, metadata, reaper and reset paths. Validation and the
   write need one transaction or an equivalent database-enforced guarantee.
   The guarded token must survive pool checkout; a process-only lock is not a
   fleet fence. Account for active transactions when revoking a generation.
3. Enforce the fence for mixed versions at the database privilege or trigger
   boundary, including old workers' direct SQL and all writers. Roll out only
   after inventorying roles and draining or upgrading old workers; define
   recovery if old workers cannot write, migration ordering and rollback.
4. Bind completion to persisted evidence and artifact identity, and make the
   final status/event transition atomic with the durable state it asserts. A
   database transaction cannot itself make a separately written filesystem
   artifact atomic: define publication, crash recovery, authentication and
   verification across that boundary.
5. Keep existing and unknown-history runs unknown. Require multi-connection
   old/new-worker, stale-token, concurrent-resume, kill, rollback and artifact
   failure tests on disposable PostgreSQL before enabling a consumer gate.

Until those requirements are met, `prior_session_evidence` and `scope_coverage`
remain unknown. #135 adds observations only and is held; it does not change
readiness or authorize an image release.
