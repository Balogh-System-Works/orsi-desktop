# O.R.S.I. Portable maintenance policy

Portable feature development is frozen at `portable-v1.0.0`. The accepted source is
`afff027dff93a0eaec1c0efbe8beaaf65dcca838` (Portable Node 004).
The annotated tag identifies the source. The archived node and its SHA-256
identify the accepted Windows payload. A new export can differ even at the
same source revision.

## Scope

Portable accepts security patches, confirmed bug fixes and compatibility
improvements that preserve its existing capabilities. A shared runtime change
may be backported selectively when it addresses one of those needs and passes
Portable regression testing. Record the affected behavior and the evidence
for each change.

Desktop Workstation development proceeds separately. Persistent memory,
workstation layout changes and other Q1 2027 Desktop initiatives are outside
Portable's scope. Desktop merges and dependency updates do not flow into
Portable automatically.

## Preparing a maintenance release

1. Start from the most recent accepted Portable tag, initially
   `portable-v1.0.0`. Review the complete difference from that tag. Select
   individual fixes and their necessary dependencies. Do not base a release
   on the current Desktop `main` or merge it wholesale. Shared ancestry
   alone does not establish that a revision belongs to the maintenance line.
2. Follow the [contribution guidance](../CONTRIBUTING.md) and
   [security policy](../SECURITY.md). Verify the affected behavior with
   synthetic data and exercise relevant Portable regressions, including
   relocation, permission boundaries and worker reporting where applicable.
3. Check dependency provenance, exported files and manifest hashes. Record
   the source revision, export exclusions, test results, limitations and
   ThinkPad acceptance against the exact candidate. Resolve any release
   blockers before tagging.
4. Preserve the accepted bytes, checksum, evidence and previous rollback
   payload. Use a new annotated Portable tag at the tested commit. Never
   move an existing release tag. Keep payloads private unless distribution
   is explicitly approved.

## Desktop deployment pin

[Deploy a portable node](getting-started.md#deploy-a-portable-node) uses the
exact commit in [frozen_source.py](../app/portable/frozen_source.py).
Desktop downloads its public source snapshot, checks the paths and SHA-256
of every file before running the tagged bootstrap, and provisions dependencies
directly from upstream. The private accepted ZIP stays outside this workflow.
New tags, releases and Desktop commits cannot change the selected revision.

After explicit Portable acceptance, promote a maintenance version in a reviewed
Desktop change. Verify the annotated tag target, then update the tag, commit,
source digest and accepted application and runtime digests together. Update
Node.js and [project package pins](../packaging/portable-project.lock) only
when approved. Check the source mapping against Git blobs with Windows CMD
line endings. Recompute inventory digests with deployment._inventory_digest
over the accepted fresh node's source_files, separating application files from
runtime/ files. The cloud runtime comparison omits pip's installation-specific
RECORD and REQUESTED files. The final node manifest still verifies every file.
Optional CPU and CUDA support uses the same revision's installers and separate
model data. The accepted cloud runtime digest does not cover these variants.

Run the frozen-source and deployment tests and compare a clean online deployment
against the approved inventory. Once merged, new Desktop clones use that pin.
Existing Desktop checkouts need the updated pin to pick up a maintenance release.
Existing deployed nodes remain unchanged.
