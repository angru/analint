# analint roadmap

**0.6.1** was published on 2026-12-06. It improves long `Reachable` witness
extraction under `--fast` and reports native limits that force stock fallback
as `fast.limit_reached`. This roadmap is the single source of truth for status
and priorities. One controller coordinates the work.
[PyPI](https://pypi.org/project/analint/0.6.1/) ·
[GitHub release](https://github.com/angru/analint/releases/tag/v0.6.1) ·
[Changelog](CHANGELOG.md)

`exness-spec` requires `analint>=0.6.1`. Its recorded full `--fast` run on
0.6.1 passed in 18.44 s with a warm native cache, covering 368 scenarios,
26 queries, 12 invariants and 45 flows.
[Exness dependency](https://github.com/angru/exness-spec/blob/bdae16a/pyproject.toml) ·
[Benchmark record](docs/design/135-engine-portfolio.md#current-behavior-and-measurements)

## Current priorities (2026-12-06)

1. **Finish the engine portfolio.** Phase 1 merged the per-check router,
   profiles and overrides. The SMT-BMC prototype and the initial Z3 backend
   for `Reachable` on a single wide integer field also merged. Phase 2,
   learning routes in `analint.lock` and reusing them with plain `check`
   or read-only `--locked`, is in review. The design records the owner’s
   rollout decisions and the remaining phase 3–4 work. Extend SMT support
   beyond the single-counter case and use replayed firings to prove actions
   live in `DeadActions`. Complete exact coverage is still required to
   declare an action dead.
   [#135](https://github.com/angru/analint/issues/135) ·
   [Design](docs/design/135-engine-portfolio.md) ·
   [#157](https://github.com/angru/analint/pull/157) ·
   [#159](https://github.com/angru/analint/pull/159) ·
   [#154](https://github.com/angru/analint/pull/154) ·
   [#158](https://github.com/angru/analint/pull/158)

   Done when the lock lands, broader `Reachable` witnesses and live
   `DeadActions` firings replay through the kernel, Exness verdicts agree with
   0.6.1, and cold and locked runs are compared with BDD and stock against the
   [2,000-state broker baseline](benchmarks/broker/results-2000.json).

2. **Improve stock exploration speed.** The broker M6 profiles are recorded.
   A work-in-progress compiled-guards patch is available outside this
   repository. [#106](https://github.com/angru/analint/issues/106) ·
   [M6 measurements](https://github.com/angru/analint/pull/156)

   Done when an optimization shows a repeatable gain on the broker benchmarks
   with matching verification reports.

3. **Extend per-check derived models when a consumer needs them.** Use the
   existing design for further projected safety proofs, finite havoc, named
   views and verified environments.
   [#83](https://github.com/angru/analint/issues/83) ·
   [Derived-model design](research/37-per-check-derived-models.md)

   Done when a concrete consumer case has a smaller model, an explicit proof
   scope and a check against the exact model.

4. **Revisit model and state-store ownership when consumer evidence warrants
   it.** Evaluate a validated immutable preparation boundary for model reuse
   and explicit state-store ownership for long-lived in-process consumers.
   [#11](https://github.com/angru/analint/issues/11) ·
   [#12](https://github.com/angru/analint/issues/12)

   Done when a reproduced blocker is resolved and tests cover revision
   isolation or memory release while other exploration results stay readable.

## Completed since 0.3.0

- 0.4.0 added effect type checks, improved recovery diagnostics and exposed
  slice, observed-value and exploration-work diagnostics (#77, #78, #68).
- 0.5.0 added exact symbolic checking, made invariants pure checks, and
  corrected reachability and presence semantics. It added scoped recovery,
  change rules, conditional expressions and explicit exploration limits
  (#115–#121, #130).
- 0.6.x sped up exploration with limits and wide integer domains, improved long
  witnesses and fallback diagnostics, and tightened entity and scenario
  validation (#136, #137, #139, #141, #144, #146, #150). Boolean parameter
  support and the sliced root and actionless TLC fixes also shipped
  (#140, #142). Follow-ups #125 and #133 closed on 2026-12-06.
  [Changelog](CHANGELOG.md) ·
  [#125](https://github.com/angru/analint/issues/125) ·
  [#133](https://github.com/angru/analint/issues/133)

## Longer-term work

- **Semantic diff and implementation links.** Revisit model-level diffs
  and links from specs to implementation when a consumer needs them.
  [Engine realignment](research/17-engine-audit-and-realignment.md)
- **DSL expressiveness.** Derived fields, lifecycle transition guards and
  domain-specific aliases remain demand-driven. Add primitives when the
  verifier can check their semantics.
- **Verification scaling.** Revisit partial-order reduction, performance
  history infrastructure and a wider native rewrite when measured workloads
  justify them. Consider a public intermediate representation when an
  external consumer needs it.
  [Backend decisions and measured triggers](research/36-p5-e-decision-inputs.md)

Verification covers safety and bounded reachability. Preserve explicit
inconclusive results for incomplete proofs. General temporal liveness remains
outside the current scope.
