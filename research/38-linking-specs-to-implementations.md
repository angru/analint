# 38 — Linking a spec to the services that implement it

**Date:** 2026-12-19
**Status:** deferred. No analint change is planned. This note records the direction
to try if a consumer needs the link.
**Supersedes:** the `Service(implements=[...])` layer proposed in research/11 §3 and
the claim in research/10 §3 that the missing bridge is the product's biggest gap.

## 1. Decision

analint checks that a business model is correct and stays correct as it changes.
That is useful without any link to code. A spec does not name services,
repositories or components. If a link is needed, it lives on the service side and
is built outside analint, on top of its existing output.

## 2. Why the spec should not know about services

One business action is often carried out by several services, and each service sees
only part of the state. Services are split, merged and renamed while the rule stays
the same, so naming them in the spec would add churn unrelated to the business.

Running spec scenarios against an implementation does not solve this in general. A
prototype replayed the `ecommerce` scenarios against a small SQLite shop, using the
kernel as the oracle. It caught four of five planted bugs, and all five after adding
generated boundary cases. That works when one component owns the whole rule. Across
services it needs a model of each service or mocks for its neighbours, and it
overlaps with their unit tests.

## 3. Proposed shape

Each service repository keeps a small file next to its code. Names are illustrative.

```yaml
spec: shop-spec
components:
  - name: account-api            # one entry per separately deployed application
    path: apps/api
    decides:                     # the rule is enforced here
      - close_account: 7c1f02ab  # rule fingerprint at the last review
  - name: payout-worker
    path: apps/worker
    participates: [closing]      # takes part in this process (a Contract id)
```

- **Direction.** The implementation points to the spec. A cross-service index is
  generated from these files and never edited by hand.
- **Component size.** One entry per deployed application. Consumers, producers and
  topics inside it are left out, because they change often and can be found in code.
  Backstage draws a similar line between components, APIs and resources
  ([system model](https://backstage.io/docs/features/software-catalog/system-model)).
- **Two levels.** Link to a `Contract` by default, and to an action only where the
  decision is made.

The second point follows from the history of a large private specification, 2026-11-19 to 2026-12-19
(157 first-parent commits, top-level declarations compared by syntax tree):

| | Now | Removed | Edited |
|---|---|---|---|
| Contracts | 21 | 0 | not measured |
| Actions | 190 | 17, in 6 commits | 358 |

A renamed declaration counts as removed. Edits made only in a shared rule are not
counted, so 358 is a lower bound.

## 4. Keeping the links true

| Change | Detection |
|---|---|
| An action is removed or renamed | Its id is missing from `analint show` |
| A rule changes | Its fingerprint differs, so the link needs another review |
| A component is removed or moved | Its path is missing |
| Nobody implements an action | It is absent from the index |
| A link is simply wrong | **Not detectable mechanically.** It needs a review |

Doorstop uses the same mechanism for requirements: a link stores the fingerprint of
its parent and becomes suspect when the parent changes
([validation](https://github.com/doorstop-dev/doorstop/blob/HEAD/docs/cli/validation.md)).

The fingerprint should hash the resolved `pre`, `effect`, `post`, `ensures` and
`emits` from `analint show action`, and leave out `explore_pre`, which bounds the
search and is not a business rule. In a trial edit of one shared condition, exactly
the five actions whose rules changed got a new fingerprint, out of 281 registered
actions. Their own source text had not changed.

## 5. Upkeep by an agent job

Matching code to business rules takes judgement, so an agent job fits better than a
static tool. A possible pipeline, triggered when a change is merged into a service:

1. Read the merged diff, the service's link file and the latest spec.
2. Run the mechanical checks from §4.
3. Decide whether the code still follows the linked rules, and whether new code
   implements an action that is not linked yet.
4. Open a merge request updating the link file, with references to the service change
   and the related spec change.
5. Report a mismatch between code and spec separately. Do not settle it by editing
   either side: which one is right is a human decision.

A spec change needs the opposite trigger: the index lists the components whose links
became stale. The agent's verdict is a review, not a proof, and must not be reported
as an analint result.

## 6. What analint already provides

`analint show -p SPEC` lists contracts and actions. `show contract ID` lists the
actions of one process. `show action ID` returns the resolved rules. This is enough
to build the pipeline outside analint.

## 7. When to revisit

Try one business process with three to five real services before building anything
general. Measure whether the index finds the right services, how many stale links
turn out to matter, and how much review the upkeep takes.
