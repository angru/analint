# analint roadmap

**0.19.1** makes [`check --base REV --full`](docs/cli.md#full-change-review)
usable on large specifications. It lists the rules changed since a revision.
[Review a rule change](docs/cli.md#mutate) and replay candidate flows.
[PyPI](https://pypi.org/project/analint/0.19.1/) · [Changelog](CHANGELOG.md)
This roadmap is the single source of truth for status and priorities.

A large private specification commits its `analint.lock`. On 0.7.5
its full `--locked` run passes in about 25 s (1533 scenarios, 28 queries,
20 invariants, 240 flows, all BDD).
[Benchmark record](docs/design/135-engine-portfolio.md#current-behavior-and-measurements)

## Current priorities (2026-12-23)

1. **Evaluate inductive safety proofs.** The experimental
   [check --prove](docs/cli.md#inductive-safety-proofs) pass is available
   with the SMT extra. Compare its results against exhaustive exploration and
   investigate hypothetical steps before promoting them to examples.
   [#250](https://github.com/angru/analint/issues/250)

2. **Widen the SMT fragment if consumer models need it.** The owner’s rollout
   decisions are recorded in the engine portfolio design.
   [#135](https://github.com/angru/analint/issues/135) ·
   [Design](docs/design/135-engine-portfolio.md#reporting-phases-and-owner-decisions)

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
- 0.7.0 completes #135 phases 1–3 with per-check routing, learned routes and
  read-only CI, and SMT-BMC witnesses for `Reachable` and live `DeadActions` firings.
- [#106](https://github.com/angru/analint/issues/106) closed after the [M6 measurements](https://github.com/angru/analint/pull/156) showed no repeatable speedup.

## Longer-term work

- **Semantic diff.** Revisit model-level diffs when a consumer needs them.
  [Engine realignment](research/17-engine-audit-and-realignment.md)
- **Implementation links.** Deferred, with no analint change planned. Specs do not
  name services. Links would live in service repositories and be maintained by an
  agent job outside analint.
  [Direction and evidence](research/38-linking-specs-to-implementations.md)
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
