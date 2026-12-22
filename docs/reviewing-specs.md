# Reviewing a specification that passes

Start with one question. **If a developer broke this requirement in exactly one
place, which check would fail?** Name the action, the input, and the observable
result before reading the implementation. A passing run establishes properties
of the declared model. The link to the requirement still needs evidence.

## A booking desk with three seats

Suppose an operator gives you this rule.

> Three seats are available. Confirmed bookings and temporary holds share that
> capacity. The desk and the website may each sell a free seat. A customer
> may confirm a hold even when all seats are taken. The desk cannot sell
> while it is closed.

Write down the decisions in the operator's units. These rows are small enough
for a reviewer to check without reading Python.

| Confirmed | Held | Desk | New desk sale | New web sale | Confirm a hold |
| --- | --- | --- | --- | --- | --- |
| 1 | 1 | Open | Allow | Allow | Allow |
| 2 | 1 | Open | Refuse | Refuse | Allow, ending at 3 confirmed and 0 held |
| 1 | 1 | Closed | Refuse | Allow | Allow |

The question at capacity is whether the action **uses another seat**. Sharing
the capacity guard across all three actions would introduce a bug. Sharing it
across just the two sales prevents their limits from drifting apart.

### Three ways to get a misleading PASS

| Tempting shortcut | What can go wrong | Stronger example |
| --- | --- | --- |
| Build the full-house example with `confirmed=CAPACITY - 1` and `held=1`. | Raise the limit to four and the example moves with it. | Keep an independently sourced refusal at 2 confirmed and 1 held, and an acceptance at 1 and 1. |
| Test a full desk sale with the desk closed. | The refusal survives removal of the capacity guard. | Keep the desk open for the capacity test. Close it in a separate test with a free seat. |
| Exercise capacity only at the desk because the website shares its predicate. | The website can stop using that predicate without breaking the desk tests. | Exercise both entry points. Also confirm a hold at capacity and check both counters. |

### A runnable review

Save this as `spec.py` in an empty directory. The documentation tests run
this block and deliberately break it. The fixed numbers in the examples
are independent evidence for the rule. They are meant to stay fixed if
someone edits `CAPACITY` by mistake.

```python title="spec.py"
from analint import Action, Add, Entity, Expect, Scenario, Spec, Subtract


class Seats(Entity):
    confirmed: int = 0
    held: int = 0
    desk_open: bool = True


CAPACITY = 3
free_seat = Seats.confirmed + Seats.held < CAPACITY
desk_sale = Action(pre=[Seats.desk_open, free_seat], effect=[Add(Seats.confirmed, 1)])
web_sale = Action(pre=[free_seat], effect=[Add(Seats.confirmed, 1)])
confirm_hold = Action(
    pre=[Seats.held > 0],
    effect=[Subtract(Seats.held, 1), Add(Seats.confirmed, 1)],
)

sales = [
    Scenario(
        id=f"{channel}_{case}",
        action=action,
        given=[Seats(confirmed=confirmed, held=1, desk_open=opened)],
        expected=expected,
        then=[Seats.confirmed == 2, Seats.held == 1] if expected == Expect.PASS else [],
    )
    for channel, action in (("desk", desk_sale), ("web", web_sale))
    for case, confirmed, opened, expected in (
        ("last", 1, True, Expect.PASS),
        ("full", 2, True, Expect.FAIL),
        ("closed", 1, False, Expect.FAIL if channel == "desk" else Expect.PASS),
    )
]
convert_full = Scenario(
    action=confirm_hold,
    given=[Seats(confirmed=2, held=1)],
    then=[Seats.confirmed == 3, Seats.held == 0],
)
spec = Spec(
    id="seats",
    name="Seat reservations",
    actions=[desk_sale, web_sale, confirm_hold],
    scenarios=[*sales, convert_full],
)
```

Run these commands from that directory with analint 0.14.0 or later.

```bash
analint check . --strict
analint refs --actions CAPACITY -p .
analint show scenario desk_full -p .
analint check . --only scenario:desk_full --only scenario:web_full --only scenario:convert_full
```

The full run should pass seven scenarios. `refs --actions` should show
`CAPACITY → free_seat → desk_sale` and `CAPACITY → free_seat → web_sale`.
The missing path to `confirm_hold` is intentional. A source graph alone
cannot tell you whether it is missing by design. Read the requirement.

### Try to fool the examples

In a disposable copy, make **one edit at a time**. Run the full check after
each edit and restore the original before trying the next. Inspect the failed
IDs and the reason. A syntax error, failed import or unrelated warning is
not evidence that the example detects the defect.

| Edit | Expected failures | What it tests |
| --- | --- | --- |
| Change `CAPACITY = 3` to `CAPACITY = 4`. | `desk_full`, `web_full` | Independent limits |
| Remove `free_seat` from the desk guard only. | `desk_full` | The open desk actually checks capacity |
| Add `free_seat` to the guard of `confirm_hold`. | `convert_full` | Converting an existing hold stays possible |

Now weaken the examples in separate copies and try to get a misleading PASS.

1. **Moving boundary.** Raise the limit to four. Change the `full` row from
   `2` confirmed seats to `CAPACITY - 1`. Both examples now test a total of
   four. Neither catches the newly allowed sale at three.
2. **Masked refusal.** Remove the desk capacity guard. Set `opened=False`
   in the `full` row. The desk refuses because it is closed. Which other
   guard could cause the same refusal in your spec?
3. **Untested entry point.** Remove the website capacity guard and omit
   only `web_full` from the generated cases. Six scenarios pass. The desk
   still uses the shared predicate, so testing it says nothing about the website.

Every run above passes `--strict`. Each has lost a different piece of evidence.

For a real change, start with the one bypass that would be most costly to
miss. A [`--what-if` file](cli.md) can add independent examples. To remove an
existing guard for an experiment, edit only a disposable copy. Keep the
example in the project and discard the broken implementation.

## Keep requirements separate from search limits

Imagine the operator now allows 300 seats. A slow check is a reason to
inspect the state space. Adding `Seats.confirmed < 3` to `desk_sale.pre`
would silently change what the desk sells. Moving that expression to
`explore_pre` preserves concrete sales but still hides the fourth sale from
exploration through this action. Neither approach establishes what happens
at 300. Keep a fixed boundary example at 300, record any smaller search
domain and state which question remains unanswered. Check
`exploration_limited` on each passing property. Exercise the fourth sale in
a flow even if the action fired on the first three sales.

For this example, the default state has zero holds and no action creates
one. The `convert_full` scenario exercises a supplied snapshot. It cannot
establish that a customer can obtain a hold. If the requirement includes
placing holds, model that transition and check the whole journey from the
intended start. See [initial states](concepts.md#initial-states-and-domains)
and [search limits](concepts.md#slices-budgets-and-repeated-checks).

## Trace inputs across processes

Suppose another process adds a `has_hold` flag to decide whether a customer
can confirm a seat. A fixture with `has_hold=True` can stay true even after
the customer converts the last hold. For the single pool above, start with
one hold, run `confirm_hold`, check that `Seats.held` fell to zero and require
`Refused(confirm_hold)` on the next attempt. This tests that the first
operation consumed the right to confirm.

Use `analint refs Seats.held -p PATH` to find who writes and reads the count.
Check identity and timing before reusing it. If several customers share
the pool, a positive total alone cannot establish who owns a hold. If a
separate system reports holds, document the owner and time of its snapshot.
Test a later change that could invalidate it, such as a cancellation.

## Review a larger specification

| Review question | Common mistake | Evidence to collect |
| --- | --- | --- |
| What did the source actually say? | Guess the unit, rounding, effective date or exception. | Record the source, affected population and exact boundary. Label an assumption and give the smallest example that distinguishes interpretations. |
| Where does the rule live? | Copy a formula into a second process or rebuild classes in a test. | Use ordinary imports and one root `Spec`. Follow `refs --source`, then `refs --actions` on a trusted checkout. Inspect group members separately. Check each exception before sharing a predicate. |
| Did the test really run? | Add a scenario but omit it from the relevant `Contract` or `Spec`. | Use `show` and verify its ID in the check result. Run the full check after a focused selection. |
| What changed in generated cases? | Compare counts only. Two distinct cases can become identical with both IDs intact. | Compare IDs and concrete inputs, bindings, expectations and steps against a saved baseline. Inspect `impact --base main` and `loop_review`. Search for fixed examples too. |
| Does the system reach the example? | Treat a hand-built `given` state as evidence that a real journey can get there. | Use a `Flow` starting at the intended state or a `Reachable` query from documented roots. Inspect the trace. |
| What did exploration exclude? | Make a slow run pass by tightening a business guard, dropping a root or limiting the search without saying so. | Inspect `--explain-work` and the [verification scope](concepts.md). Preserve business rules. Document any search restriction, check which states it excludes and report unresolved properties. |

When an upstream requirement changes intentionally, update the source record
and derive new fixed examples from it. Keep an example of a neighboring case
that should stay unchanged. When the source is silent, report the open
question instead of treating the current implementation as the answer.

## What to put in the review

A short review for the booking example might read as follows.

> The operator counts holds towards the three-seat limit. Desk and web sales
> both use `free_seat`. Removing it from the desk alone fails `desk_full`.
> `convert_full` still converts a hold at capacity. The seven scenarios pass.
> Hold expiry and concurrent sales are outside this model.

An independent reviewer can start from the requirement and predict the
outcomes before reading the patch. Compare those predictions with the actual
examples. A disagreement is a reason to revisit the model or the source.
