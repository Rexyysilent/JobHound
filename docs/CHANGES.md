# Current implementation changes

## Unreleased: optional digest labels and scorecard

- Number the full cards actually rendered in saved files and frozen messages.
  Label a saved digest or reply to the email; repeated labels are idempotent.
- Report the discovery-to-action funnel by source and overlapping role lanes,
  with rejection reasons, late replies and an optional Sunday summary.
- All automatic behavior is off by default. See [the setup and commands](../README.md#which-cards-led-to-action-opt-in).

## November 25, 2026: job-search accuracy and run diagnostics

- Read exact EU Greenhouse postings through the native API and reconcile only
  internally inferred board-name hints with the same verified posting.
- Evaluate accepted live hydration at retrieval completion; preserve original
  observation times across deterministic replay and reject future cache evidence.
- Prioritize exact native leaves within existing verification budgets. Unsent
  budget/cadence/cooldown deferrals do not exhaust a vacancy's retry allowance.
- Preserve Ashby remote/hybrid and direct-link-only semantics, Lever's complete
  requirement/salary/location fields, and Greenhouse's original publication date.
- Keep applicant residence separate from remote work. Interpret structured
  deadlines consistently, including publisher extensions and explicit closures.
- Exclude counted job directories, personal social posts, foreign onsite roles
  and out-of-scope practitioner/management occupations while retaining valid
  recruitment, administrative support and remote alternatives.
- Add full-cohort saved-run quality diagnostics and compact review exports with
  exact snapshot/file hashes and explicit size-limit fallback. Diagnose missing
  facts and collection coverage without claiming externally measured accuracy.
- Label digest totals as matched candidates and include saved run fingerprints
  in newly staged durable delivery summaries.

See [job-search accuracy](job_search_accuracy.md) and
[run-quality diagnostics](run_quality.md) for behavior, usage and limits.

## October 23, 2026: preserve distinct posting identities

- Replace fuzzy cross-posting collapse in V3 and default V4.2 with explicit
  posting identity; preserve separate requisitions and applicant locations.
- Retain meaningful URL query/path differences and Unicode names, including
  Bengali text and distinct C++/C# specialisms. Deterministic selection no longer
  depends on input order or acquisition timestamps.
- Give V4.2 URL-bound IDs and preserve successful old notifications only when
  immutable receipt-linked evidence proves the same posting. Failed sends,
  conflicting identities and incomplete history do not establish that proof.
- Add synthetic pipeline, replay, storage and receipt regressions. Existing
  duplicate/conflict controls now supply the posting identity or accepted
  original-page lineage they depend on.

See [identity rules and migration boundaries](opportunity_identity.md), including
the V3 resurfacing and V5.5/outbox compatibility limits.

## Earlier implementation

- Reconcile selected pre-allocation setup checklists: preserve user completion,
  suppress obsolete reminders and keep payable/allocation status unconfirmed.
- Preserve explicit reviewed no-AI restrictions in assigned-work instructions
  and completed status without rejecting valid manual work.
- Apply explicit form boundaries to provider plain descriptions and reject
  forged internal closure markers; add native compound requirement witnesses.

- Exclude explicitly delimited plain/visible application forms; retain genuine
  role tails and hold uncertain boundaries.
- Enforce explicit onsite obligations and exact expert domains without rejecting
  supported remote alternatives or generalist work.
- Keep buyer acknowledgments out of action-change fingerprints, with proven
  destination-specific adoption of old delivery material and archived-thread compatibility.

Updated October 18, 2026. This public snapshot includes the cumulative reviewed
implementation work and subsequent security/digest fixes. Private handoff
archives, captured job text and runtime receipts are not distributed.

## Evidence and action correctness

- Exact 60-audio-minute compensation retains its output unit. Vendor work pace,
  approval processing and payment-delay claims remain separately attributed;
  bounded digest excerpts do not invent hourly earnings or first-payment dates.
- Optional dated equipment declarations keep webcam compatibility explicit.
  Phones are not presumed webcams; required, preferred and assessment-only
  demands retain separate action consequences and completed-work bookkeeping.
- Multi-posting JSON-LD pages require one unambiguous exact-URL role. Sibling
  degrees and campaign pay cannot supply the requested leaf's evidence.
  See [the behavior and configuration guide](handoff_boundaries.md).

- Explicit payout minima are compared with the exact fixed amount from the same
  compensation observation. Fee tiers are not minima, hypothetical aggregation
  is not a balance, and an allocated-work plan cannot bypass the amount check.
- Optional dated language declarations distinguish spoken/written capability
  and task preferences. Conflicts remain checks; profile evidence survives
  immutable context capture and is rebuilt when an assessment is reused.
- Reviewed outbound observations retain bounce and alternate-message history
  without establishing buyer replies, conversion or contact verification.
  Record-only events leave action material and delivery revision selection intact.

- Job status updates render compact lifecycle labels, reasons and safe next
  steps. Exhausted verification leads no longer appear as full Verify cards.
  Active cards, completed-step waiting advice and immutable delivery history
  retain their existing behavior; ranking and card limits are unchanged.

- Requirement-local skill/years/modality extraction; employer addresses and
  pronouns do not become applicant residency restrictions.
- Native JobPosting compensation, dates and applicant geography survive
  hydration. Exact identity preserves path/query case and rejects unrelated
  page blocks. Run metadata binds code, dependencies and frozen replay inputs.
- Literal approval is required for paid actions. Public suitability blockers
  veto readiness, including blockers added by the later optional risk review.
- Active and historical application attempts remain separate. Alias review
  binds exact observation identity and retains earlier scoped outcomes.

## Native buyers, exact roles and source budgets

- Bounded Discourse reads rederive buyer/seller ownership, quotations, demand
  dates, substantive updates and closure. Current buyer terms have revision IDs;
  older amounts remain history and do not establish an agreed quote.
- Exact Turing/micro1 readers retain native role identity and requirement
  sections; an empty shell or mismatched role stays partial.
- Visible application controls and navigation no longer supply native-role
  language or pay evidence. Dropdown options cannot reject an otherwise
  compatible role; genuine requirements outside forms remain enforced. Omitted
  sections have content hashes linked to the full fetched-body hash.
- The same boundary now covers V5.5 ATS HTML descriptions, Lever requirement
  lists and generic JobPosting/visible-page hydration. Original fields remain
  intact, generic form text cannot close a role, and uncertain control boundaries
  cannot claim complete extraction. Matching plain/HTML views use structural
  boundaries; unmatched plain claims are preserved. Legacy conversion is unchanged.
- Source-plan overlays share HTTP budgets with logical search/inspection caps.
  Cadence changes need adequately covered checks; partial or failed retrieval
  cannot count as a healthy zero-yield observation. Category/page failures
  preserve earlier successful records.

See [community revisions](community_revisions.md), [exact roles](exact_roles.md)
and [source policy](source_policy.md).

## Assessment, work and delivery review

- Assessment approvals belong to one exact step and revision. Work scope,
  allocation, routes, costs, prerequisites, deadlines and estimates retain
  their own identities and typed evidence.
- Agreement, delivery, acceptance, invoice, settlement and received payment
  are distinct events. Unknown effort or payout evidence stays unknown.
- Disposable handoff signals share the existing PriorityKey and receipt
  machinery. Supported urgency and substantive buyer changes can affect
  ordering; weak leads do not fill quotas.
- Accepted baselines are specific to each destination. Unsuitable historical
  drafts, mixed current drafts and attempted/uncertain sends have separate
  retirement, explicit reissue and reconciliation rules. Receipt history and
  immutable generations are retained.

See [assessment revisions](assessment_revisions.md), [work outcomes](work_outcomes.md),
[readiness](action_readiness.md), [aliases](outcome_alias_review.md) and
[handoff signals](handoff_signals.md).

## Local operation and compensation

- A keyless local workspace supports named profiles, diagnostics, reviewed
  inputs, fictional demos and closed-state backup/restore with checksums and
  database integrity checks. It rejects foreign paths, links and active state.
- Root public examples assert no qualifications. Fictional local demo policies
  are separate and selected explicitly. The demo clones its interpreter policy
  so a disabled live switch cannot produce incompatible outcome identities.
- Revenue, funding, valuations, pool-level payouts, customer values and expense
  allowances remain auditable claims and cannot become worker wages. Validated
  European number/unit formats retain literal ranges. Cash benefits retain
  conditions separately from base pay.

See [local setup](local_alpha.md) and [compensation attribution](compensation_attribution.md).

## Security and daily digest fixes

- SMTP and IMAP verify TLS certificates. Public-page connections use validated
  public IPs with original-host HTTP/TLS identity; unsupported proxies fail closed.
- JobPosting/parent identity and cache-boundary tests prevent unrelated native
  evidence from verifying another listing.
- Hosted-board copies remain excluded until an original is resolved. Resource
  pages and roundups fail vacancy gates in both headline and compact pools.
- Native buyer requests with over 60 days without substantive buyer activity
  become historical/watch records. Fresh buyer activity can restore eligibility;
  seller replies, acknowledgments and cosmetic edits cannot.
- Task fit and role priority are labeled separately rather than printed as a
  slash pair.

These are implemented regression protections. Independent recommendation quality,
expanded source effectiveness and live outcome integration remain the bounded
work listed in [the roadmap](ROADMAP.md).
