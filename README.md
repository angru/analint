# analint

[![Quality](https://github.com/angru/analint/actions/workflows/quality.yml/badge.svg)](https://github.com/angru/analint/actions/workflows/quality.yml)
[![codecov](https://codecov.io/gh/angru/analint/branch/main/graph/badge.svg)](https://codecov.io/gh/angru/analint)
[![PyPI](https://img.shields.io/pypi/v/analint.svg)](https://pypi.org/project/analint/)
[![Python](https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14%20%7C%203.15-blue.svg)](https://pypi.org/project/analint/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](https://github.com/angru/analint/blob/main/LICENSE)

**A Python DSL for declaring and verifying how a system behaves.**

[Documentation](https://angru.github.io/analint/) ·
[First-spec tutorial](https://angru.github.io/analint/getting-started/) ·
[CLI reference](https://angru.github.io/analint/cli/)

Requirements live in Word, Confluence, and Miro — readable by humans, but impossible to check for contradictions, diff, or hand to an AI agent. Code is the other extreme: too low-level. analint sits in the middle: **Python that reads like a specification and checks like one.**

```python
checkout = Action(
    pre=[
        Wallet.balance >= Order.total,
        Order.status == OrderStatus.PENDING,
    ],
    effect=[
        Set(Order.status, OrderStatus.PAID),
        Subtract(Wallet.balance, Order.total),
    ],
)

sc_broke = Scenario(
    name="Insufficient balance",
    action=checkout,
    given=[
        Order(id="o1", total=50.0, customer_id="c1"),
        Wallet(balance=10.0, customer_id="c1"),  # 10 < 50 → blocked
    ],
    expected=Expect.FAIL,
)
```

```
analint examples/ecommerce/

SCENARIOS
  PASS  checkout/happy           (6 rules)
  PASS  checkout/no-funds        (6 rules)
         ↳  PRE failed: Wallet.balance >= Order.total
         ↳  correctly blocked — rules rejected this data as expected
```

It is not limited to business analytics: the same primitives describe game rules and narrative consistency — see [`examples/cloak/`](https://github.com/angru/analint/blob/main/examples/cloak/spec.py), the classic *Cloak of Darkness* IF benchmark expressed as a verifiable spec.

---

## Installation

The checkout targets **0.18.0**. Install `analint[smt]` to try
[experimental inductive proofs](https://angru.github.io/analint/cli/#inductive-safety-proofs)
with `check --prove`. Use the experimental
[`mutate` command](https://angru.github.io/analint/cli/#mutate) to find missing
checks after a rule change. See how `refs --actions` traces
[shared rules to actions and examples](https://angru.github.io/analint/cli/#trace-a-rule-to-registered-actions-and-examples)
and read the [migration notes](https://angru.github.io/analint/dsl/#migrating-to-0180).
Use `analint --version` to check your installed package.

```bash
pip install analint
# or with uv:
uv add analint
```

---

## Quick start

Create `spec.py` and run `analint .` in the same directory.

```python
from analint import Entity, Action, Scenario, Spec, Expect

class Item(Entity):
    price: float
    stock: int

class Budget(Entity):
    amount: float

buy = Action(
    pre=[
        Item.price > 0,
        Budget.amount >= Item.price,
    ],
)

sc_ok = Scenario(
    name="Happy path",
    action=buy,
    given=[Item(price=10.0, stock=5), Budget(amount=20.0)],
)

spec = Spec(id="shop", name="Shop", actions=[buy], scenarios=[sc_ok])
```

The model is what `Spec` lists; `Item` and `Budget` join it because `buy` uses them.

ids are derived from variable names (`buy`, `sc_ok`) — set `id=` explicitly only when you want a different one.

---

## DSL reference

The DSL has three layers: **state** (Entity, Event), **constraints** (Invariant, predicates), and **transitions** (Action, Lifecycle). Scenarios and Flows tie them together with concrete examples.

### Entity

Typed system state. Annotate fields normally; class-level access returns a
`FieldDescriptor` usable in predicate expressions. Use `Field(...)` for
constraints on one value, and attach a `Lifecycle(...)` directly to a field
whose states have declared transitions.

```python
from enum import StrEnum
from analint import Entity, Field, Lifecycle

class OrderStatus(StrEnum):
    PENDING   = "pending"
    PAID      = "paid"
    CANCELLED = "cancelled"

class Order(Entity):
    status: OrderStatus = Lifecycle(
        initial=OrderStatus.PENDING,
        transitions={
            OrderStatus.PENDING: [OrderStatus.PAID, OrderStatus.CANCELLED],
            OrderStatus.PAID: [OrderStatus.CANCELLED],
        },
        terminal=[OrderStatus.CANCELLED],
    )
    total: float = Field(gt=0)                 # required, must be positive
    customer_id: str

Order.total                           # class level → FieldDescriptor (for predicates)
Order(total=50.0, customer_id="c1").total   # instance level → 50.0
```

`Field(default, ge=..., gt=..., le=..., lt=...)` validates constructed
instances, checks post-action values, and supplies finite numeric bounds to the
reachability engine. `Field(default, values=[...])` declares an explicit
finite scalar domain. With `saturate=True`, numeric values clamp at the
declared `ge`/`le` thresholds instead of making the transition invalid.

### Predicates

Comparison operators on fields build predicate objects; combinators are plain functions:

```python
Order.total > 0
Order.status == OrderStatus.PENDING
Wallet.balance >= Order.total          # field-to-field comparison

from analint import And, Or, Not, Implies, In, IsNull, IsNotNull

And(Order.total > 0, Wallet.balance >= Order.total)
Implies(Hook.holds_cloak, Not(Player.has_cloak))               # if A then B
In(Order.status, [OrderStatus.PAID, OrderStatus.CANCELLED])
```

Arithmetic over fields builds expression nodes — including named, reusable
ones (Quint-style derived values):

```python
Wallet.balance - Order.total >= 0
total_supply = Alice.coins + Bob.coins + Eve.coins   # named expression
supply_fits  = AlwaysHolds(total_supply <= MAX_SUPPLY)
```

Predicates are values — name them and reuse them:

```python
board_is_active = Board.status == BoardStatus.ACTIVE

create_card  = Action(pre=[board_is_active, ...])
archive_card = Action(pre=[board_is_active, ...])
```

### Invariant

A relation that must hold in **every** state — checked before an action and
re-checked after its effects. Put constraints involving one field on
`Field(...)`; use `Invariant` for relationships between fields or entities.

```python
from analint import Implies, Invariant

delivered_means_paid = Invariant(
    Implies(
        Order.status == OrderStatus.DELIVERED,
        Payment.status == PaymentStatus.CAPTURED,
    ),
    label="A delivered order must have a captured payment",
)
```

An invariant is skipped in scenarios whose `given` does not include the entities it references.

### Action

A state transition: what must hold before (`pre`), what changes (`effect`), and
what must hold after (`post`).

```python
from analint import Action, Set, Subtract

checkout = Action(
    name="Customer Checkout",
    pre=[
        Wallet.balance >= Order.total,
        Product.stock > 0,
        Order.status == OrderStatus.PENDING,
    ],
    effect=[                                       # facts about the next state
        Set(Order.status, OrderStatus.PAID),
        Subtract(Wallet.balance, Order.total),
        Subtract(Product.stock, 1),
    ],
    post=[Order.status == OrderStatus.PAID],       # optional double-entry check
    emits=[OrderPlaced(order_id=Order.id, total=Order.total, customer_id=Order.customer_id)],
)
```

**Effects are simultaneous facts, not a program.** Every right-hand side is evaluated against the *pre*-state; the order of the list carries no meaning; two effects on the same field are a structural error.

Current semantic boundary: event-driven causality is modelled through state, not
a dispatch primitive.

| Effect | Next-state fact |
|---|---|
| `Set(field, value)` | field becomes the value — a literal, an enum, or an **expression over the pre-state**: `Set(src.coins, src.coins - amount)` is the canonical form |
| `Subtract(field, amount)` / `Add(field, amount)` | sugar for `Set(field, field ∓ amount)` |
| `Create(ref, **fields)` / `Delete(ref)` | a slot in a `Scope` becomes present / absent — presence as a next-state fact (see [Bounded multiplicity](#bounded-multiplicity)) |

#### Parameterized actions

A family of similar transitions is one declaration over finite domains —
never a host-language loop:

```python
from analint import Param

src    = Param("src", AliceCoins, BobCoins, EveCoins)
dst    = Param("dst", AliceCoins, BobCoins, EveCoins)
amount = Param("amount", ge=1, le=3)   # integer range — same vocabulary as Field

send = Action(
    params=[src, dst, amount],
    where=[src != dst],
    pre=[src.coins >= amount, dst.coins <= MAX_BALANCE - amount],
    effect=[Subtract(src.coins, amount), Add(dst.coins, amount)],
)
```

The engine expands every binding that satisfies `where` into a concrete
action (`send(src=AliceCoins, dst=BobCoins, amount=2)`); traces and reports
use the parametric names. A scenario picks one binding:
`action=send.bind(src=BobCoins, dst=EveCoins, amount=2)`.

#### Bounded multiplicity

`Scope` declares a fixed finite set of identified instances of one entity
type. Instance refs work in predicates and effects, and can be a `Param`
domain:

```python
from analint import Absent, Present, Scope

class Account(Entity):
    balance: int = Field(0, ge=0, le=5)

accounts = Scope(Account, keys=["alice", "bob", "eve"])
alice = accounts["alice"]

src = Param("src", accounts)
dst = Param("dst", accounts)

transfer = Action(
    params=[src, dst],
    where=[src != dst],
    pre=[src.balance >= 1],
    effect=[Subtract(src.balance, 1), Add(dst.balance, 1)],
)

alice_pays_bob = Scenario(
    action=transfer.bind(src=alice, dst=accounts["bob"]),
    given=[
        alice(balance=3),
        accounts["bob"](balance=0),
        Absent(accounts["eve"]),
    ],
)

alice_exists = Present(alice)
```

The universe is fixed, but membership is explicit. A normal scoped snapshot is
present; `Absent(ref)` marks an allocated slot as absent; `Present(ref)` is a
predicate usable in guards and queries. In scenarios, omitted scoped slots are
also absent. Reachability defaults every scoped slot to present unless
`given=[Absent(ref)]` says otherwise. Field reads and ordinary effects on an
absent slot are rejected.

**Since 0.0.4:** `Scope(..., initially_present=False)` starts omitted
slots absent in canonical/query worlds; explicit snapshots override it. The
default stays `True`, and scenarios/flows still omit slots as absent.
`Key(ref_or_param_or_bound)` returns a slot's declared scalar/Enum key without
reading its presence. Use domain identifiers as keys to avoid parallel identity
parameters. See the [runnable identity example](docs/dsl.md#declared-keys-and-initial-presence).
Both additions are available in analint 0.0.4 and newer.

`Create(ref, **fields)` and `Delete(ref)` change that membership as next-state
facts, symmetric to `Set` over a value:

```python
from analint import Create, Delete

open_account = Action(effect=[Create(accounts["eve"], balance=0)])  # eve must be absent
close_account = Action(effect=[Delete(alice)])                       # alice must be present
```

`Create` requires the slot absent and makes it present (unspecified fields take
their defaults); `Delete` requires it present and makes it absent. The
mismatched pre-state is rejected before any effect runs, so `Expect.FAIL`
covers it. A slot's presence may change at most once per action, and the same
slot may not be both (de)allocated and written by `Set`/`Add`/`Subtract`. The
key universe stays fixed, so reachability, quantifiers and aggregates simply
range over whichever slots are present in each state.

#### Finite quantifiers

`Bound` introduces a named variable over a `Scope`; `ForAll` and `Exists`
remain explicit predicate AST nodes and work in invariants, action guards,
scenario assertions, and reachability queries:

```python
from analint import Bound, Count, Exists, ForAll, Max, Min, Sum

account = Bound("account", accounts)

all_balances_valid = AlwaysHolds(
    ForAll(account, account.balance >= 0)
)

someone_is_full = Reachable(
    Exists(account, account.balance == 5)
)

total_balance = Sum(account, account.balance)
nonempty_accounts = Count(account, account.balance > 0)
balance_range = Max(account, account.balance) - Min(account, account.balance)
```

Quantifiers and aggregates are finite and exhaustive over the **present**
instances in the registered scope. Aggregate nodes are ordinary arithmetic
expressions: they can be compared, composed with field math, used in effect
right-hand sides, and checked by the reachability engine. Over an empty
present set, `ForAll` is true, `Exists` is false, `Count` and `Sum` are zero,
while `Min`/`Max` report an evaluation error.

### Event

An observable domain fact, with a typed payload. Emitting binds payload fields to expressions over the state (the kernel materialises them). An action's `pre` may constrain an event payload by referencing the event's fields (the event instance lives in the scenario's `given`):

```python
from analint import Event

class OrderPlaced(Event):
    order_id: str
    total: float

checkout = Action(..., emits=[OrderPlaced(order_id=Order.id, total=Order.total)])

notify_vip = Action(
    pre=[OrderPlaced.total > 100],     # payload condition
    effect=[Add(Manager.alerts, 1)],
)
```

The linter validates payload bindings (fields exist, types match). Emitting an
event does not trigger another action — event-driven causality is modelled
through state (see `examples/fulfillment`, a saga chained via status fields).

### Lifecycle

Valid states of an entity field and the allowed transitions between them.
The lifecycle is declared as the field's default, so the state definition,
initial value, transitions, and terminal states stay together.

```python
class Order(Entity):
    status: OrderStatus = Lifecycle(
        initial=OrderStatus.PENDING,
        transitions={
            OrderStatus.PENDING: [OrderStatus.PAID, OrderStatus.CANCELLED],
            OrderStatus.PAID: [OrderStatus.CANCELLED],
        },
        terminal=[OrderStatus.CANCELLED],
    )
```

`terminal` states have teeth: an entity whose lifecycle field is in a terminal state cannot be modified by any action, and a transition out of a terminal state is a structural error.

### Scenario

A concrete example: initial state, one action, expected outcome.

```python
from analint import Scenario, Expect, Assert, Emitted

sc_happy = Scenario(
    name="Successful purchase",
    action=checkout,
    given=[
        Order(id="o1", total=50.0, status=OrderStatus.PENDING, customer_id="c1"),
        Wallet(balance=100.0, customer_id="c1"),
        Product(stock=5, price=50.0, name="Widget"),
    ],
    then=[
        Order.status == OrderStatus.PAID,
        Wallet.balance == 50.0,
        Emitted(OrderPlaced),
    ],
    expected=Expect.PASS,
)
```

`expected=Expect.FAIL` documents a blocked path: the scenario is **correct** when at least one rule rejects the data.

For an event-payload scenario, put the event instance in `given` — its payload
is then visible to `pre`. This checks one local transition:

```python
Scenario(action=notify_vip, given=[OrderPlaced(order_id="o1", total=500.0), Manager(alerts=0)])
```

### Flow

A flow executes an ordered journey through the transition kernel. Accepted
action steps advance the state, and `Assert` and `Emitted` check the journey
so far. Use `Refused(action)` to require a guard to reject an action while the
flow keeps its current state. An unexpected action outcome, a failed checkpoint
or an invariant violation fails the flow with a trace.

```python
from analint import Flow, Assert, Emitted

purchase_flow = Flow(
    given=[Cart(items=0), Wallet(balance=100)],
    steps=[
        add_item,
        Assert(Cart.items == 1),
        checkout,
        Assert(Order.status == OrderStatus.PAID),
        Emitted(OrderPaid),
    ],
    description="Full customer purchase journey",
)
```

`given=` is the initial state — a partial snapshot (the same one a scenario
uses): only the listed entities are present, unspecified `Scope` slots are
absent, and a step that needs an unlisted entity is rejected. It is required;
`given=[]` means an empty world and is useful only when the flow creates
everything it needs.

### Reachability queries

Scenarios check states you thought of. Queries **explore every reachable state** (BFS over the model) and answer questions you can't answer by hand — each verdict comes with a trace:

```python
from analint import Reachable, Unreachable, AlwaysHolds, NoDeadEnd, DeadActions

bridge_is_reachable = Reachable(Quest.bridge_crossed)
no_softlock         = NoDeadEnd(goal=Quest.bridge_crossed)
hp_never_negative   = AlwaysHolds(Hero.hp >= 0)
no_gold_from_air    = Unreachable(Hero.gold > 6)     # regression guard
every_action_used   = DeadActions()
```

```
QUERIES
  PASS  bridge_is_reachable        (Reachable, 9 states)
         ↳ reachable: buy_sword → fight_troll → cross_bridge
  FAIL  no_softlock                (NoDeadEnd, 9 states)
         ↳ dead end: after buy_potion the goal can no longer be reached
  FAIL  hp_never_negative          (AlwaysHolds, 9 states)
         ↳ breaks: buy_sword → fight_troll → cross_bridge ⇒ Hero.hp=-1
```

The softlock above is invisible to every scenario in the spec — nobody writes a test for a situation they didn't think of. The explorer finds it in milliseconds with the shortest trace.

- The **initial state** is built from entity field defaults; `given=[...]`
  supplies or overrides instances. `given_any=[[...], [...]]` declares an
  explicit finite set of roots.
- `initial=Initial(vary=[...], where=[...])` declares an initial relation.
  `vary` fields range over `bool`, `Enum`, bounded integer `Field`, or
  `Field(values=[...])` domains; ordinary predicates filter the Cartesian
  product. `BoundField` varies a field across an entire `Scope`.
- **Since 0.0.4:** `Initial(given=[...])` can omit `vary` to select one fixed
  candidate from defaults plus those snapshots. `Initial()` uses defaults alone;
  `where` still filters the candidate and an empty result or evaluation error
  fails validation.
- Queries quantify over every admissible root, and traces name the originating
  configuration (`init #2 ⊢ …`).
- Numeric `Field(ge=..., le=...)` constraints keep the state space finite.
  Driving a field out of range is an error with a trace; `saturate=True`
  clamps instead, for counters where only thresholds matter.
- If the state space exceeds `max_states` (default 10 000), the query reports **INCONCLUSIVE** instead of pretending.
- **Checks use property-local models.** Slices follow the actions and state
  that can affect the check. A projection can also decide a result, with its
  relation to the system recorded in JSON as `model.relation`. When present,
  `slice` describes exact exploration. `check --no-slice` explores the whole
  model.
- **What the budget leaves open, TLC can finish.** `check --tlc` exports every
  INCONCLUSIVE invariant and Reachable/Unreachable/AlwaysHolds query, on the
  slice analint used, to TLA+ and runs TLC on it. TLC keeps its states on disk
  and runs on all cores. The export mirrors the transition kernel exactly
  (presence, terminal lock, simultaneous effects, Field bounds, lifecycle
  edges); state counts match analint on every example.
  Constructs it cannot mirror (floats, `Min`/`Max`, unguarded reads of a slot
  that may be absent) are refused and the check stays INCONCLUSIVE. Results
  decided this way carry `"backend": "tlc"`. Needs Java and a TLC jar
  (`ANALINT_TLC_JAR`, or the one bundled with Quint's Apalache).
- **Repeated checks reuse unchanged work (0.0.3).** `check --cache` stores every
  exploration on disk (`~/.cache/analint`, or `$ANALINT_CACHE_DIR`), keyed by
  a digest of its slice, roots, budget and the engine itself. A later run
  explores only the slices an edit touched. The report is the one a fresh run
  gives, and anything the digest cannot describe is simply explored. On the
  broker benchmark a warm `check` takes 0.6–1.0 s instead of 2.7–5.3 s.
- Query and invariant results include `elapsed_ms` in JSON and elapsed time in
  terminal output. This measures work performed by that check: exploration is
  charged on a cache miss.
  Shared exploration is charged to its first consumer, so timings depend on
  check order. Invariants with no canonical initial state have no timing.
  Model preparation and shared
  action coverage outside a check are excluded; the sum is not total command time.
- During exploration the engine also reports **violated invariants** and **undeclared lifecycle transitions** (an effect performing `A → C` when the lifecycle only allows `A → B`).
- An ad-hoc query without editing the spec: put it in a file and run `analint check . --what-if query.py`.

```python
from analint import Bound, Count, Initial

player = Bound("player", players)
role_assignments = Initial(
    vary=[player.role],
    where=[Count(player, player.role == Role.MAFIA) == 1],
)

mafia_can_win = Reachable(Game.winner == Role.MAFIA, initial=role_assignments)
```

### Spec

The root aggregate lists the model's behaviour:

```python
from analint import Spec

spec = Spec(
    id="ecommerce",
    name="E-commerce Platform",
    actions=[checkout],
    scenarios=[sc_happy, sc_no_funds],
    queries=[paid_is_reachable],
)
```

Entities, events, scopes and lifecycles follow from the behaviour that
references them; listing them is allowed. Nothing is collected from module
globals: a behaviour object defined but not listed is reported as an orphan.

### Composition

Reusable model fragments expose an explicit `Contract`; one root `Spec`
imports those contracts:

```python
# payments.py
from analint import Contract

payments_api = Contract(
    id="payments",
    version="1.0.0",
    entities=[Payment],
    events=[PaymentCaptured],
    invariants=[payment_amount_is_positive],
    actions=[capture_payment],
)

# spec.py
from analint import Spec
from .payments import payments_api

spec = Spec(
    id="checkout",
    name="Checkout",
    imports=[payments_api],
    scenarios=[capture_payment_happy],
)
```

Composition is explicit: only contract contents and objects listed directly on
`Spec` are included (plus the entities, events, scopes and lifecycles they
reference), so private implementation actions do not leak through Python's
import graph. Duplicate ids and incomplete contract
surfaces are reported by structural validation. Multiple `Spec` objects in one
import graph are a load error rather than being merged implicitly.

`analint show contract payments -p .` reports the exact exported surface.
`--what-if` still adds hypothesis objects on top of the composed model.

---

## Project layout

The spec is loaded through a **single entry point** — `spec.py` — and its import graph defines what is in the spec:

```
spec.py             ← single file is enough for small projects

# or, multi-file (use relative imports):
myproject/
  __init__.py
  entities.py       ← Entity subclasses + enums
  events.py         ← Event subclasses
  invariants.py     ← Invariant instances + reusable predicates
  actions.py        ← Action instances
  flows.py          ← Flow instances
  scenarios.py      ← Scenario instances
  spec.py           ← lists the behaviour: Contract(s) + Spec(imports=[...])
```

```python
# myproject/spec.py
from analint import Contract, Spec

from .actions import archive_card, create_card
from .scenarios import sc_archive_ok, sc_create_ok

cards = Contract(id="cards", actions=[create_card, archive_card],
                 scenarios=[sc_create_ok, sc_archive_ok])
spec = Spec(id="myproject", name="My Project", imports=[cards])
```

Entities, events, scopes and lifecycles need not be listed: they follow from
the behaviour that references them (research/35). Nothing is collected from
module globals; a `Spec` that lists no behaviour is an "empty model" error.

A `.py` file in the directory that is not reachable from the entry point produces a warning — a forgotten import never silently shrinks the model. Likewise, a behaviour object (action, invariant, scenario, flow, query) defined in a spec module but not part of the model produces a warning — a forgotten registration never silently drops behaviour.

---

## CLI

```
analint check [PATH]              # validate: structural checks + scenario runs
  -f, --format terminal|json
  --only [KIND:]ID                # select scenarios, flows, queries or invariants (repeatable)
  --explain-invariants            # show missing inputs in scenarios and flows
  --compact                       # with JSON, group findings and summarize lists (v2)
  -s, --scenario ID   -t, --tag TAG
  --strict                        # warnings become errors
  --what-if FILE.py               # add the file's objects to the model for this
                                  # run only — test a hypothesis without editing the spec
  --max-states N                  # override every exploration budget for this run
                                  # (canonical invariant check and each query)
  --deadline SECONDS              # wall time for the whole check (POSIX; full review defaults to 5s)
  --coverage-seconds SECONDS      # shared wall time for sliced action coverage (POSIX)
  --no-slice                      # explore the whole model for every check
                                  # instead of each check's slice
  --tlc                           # decide what stayed INCONCLUSIVE with TLC
  --tlc-timeout SECONDS           # per exported check
  --cache                         # reuse explorations of unchanged slices
                                  # from earlier runs (same report)

analint show [KIND] [NAME] -p PATH   # inspect the model (JSON output)
  analint show -p .                  # overview: all ids by kind
  analint show contract payments -p . # exact imported contract surface
  analint show action checkout -p .  # pre/effect/post/emits/scenarios of one action
  analint show lifecycle Order.status -p .      # transitions, terminal, unreachable states

analint refs TARGET -p PATH       # model references or named Python declarations (JSON)
  analint refs Wallet.balance -p .   # who reads/writes the field, invariants, lifecycles
  analint refs checkout -p .         # reads, writes, emissions, scenarios and flows

analint refs --actions NAME -p PATH # load the model and trace a rule to actions and examples
analint refs --source NAME -p PATH # definition, dependencies and use sites without loading the model
analint refs NAME --to RULE -p PATH # one source path from consumer to dependency
analint check PATH --base REV      # focus never_fired notes on affected actions
analint check PATH --base REV --full -f json # final review against the original local revision
analint impact --base main -p PATH # compare source and review lost shared references (JSON)

analint trace PROPERTY_ID -p PATH # query witness or invariant counterexample, with state changes
  -f, --format terminal|json
  --what-if FILE.py               # trace a property added by a hypothesis
  --no-slice                      # whole model instead of check's slice
                                  # the property is decided as check decides it

analint PATH                      # shorthand for `analint check PATH`
```

Use `analint check . --fast --deadline 50 --coverage-seconds 10 --explain-work -f json`
to budget a CI run on POSIX. Full change review (`--base REV --full`) shares
a five-second default deadline across loading, Git comparison, validation
and all review trials. Override it with `--deadline SECONDS`.
Full review executes trusted historical Python in a separate process that does
not sandbox side effects. PASS requires completed passing current validation
and equal supported loaded models, no new diagnostics, and identical loaded
project syntax aside from comments, formatting and verified display metadata.
Changed read files or unverified inputs keep review open. Full review uses route
locks read-only, including with `--fast`. Equal models with
other syntax edits return INCONCLUSIVE with file and line locations, marking
removed syntax with `(base)`. See the
[full change review reference](docs/cli.md#full-change-review).
The coverage allowance is shared across
sliced action checks, including nested fallback calls. Reporting and process
shutdown take additional time. A partial report includes `interruption` with
the active stage, engine, location, attempts and unfinished work. Completed
checks remain visible. Invariant decisions for individual root sets are
provisional until all required roots finish. An interrupted check never learns
an unfinished route. A known failure still takes priority over an incomplete
result. Rerun against the same base with a larger deadline to finish the review.
Explicit timer options for ordinary checks require an available POSIX main-thread timer. Full review runs in a fresh timed process.

Exit codes: `0` ok · `1` findings (errors, failed checks, warnings with `--strict`) · `2` usage error · `3` spec could not be loaded · `4` inconclusive (incomplete verification or [open change review](docs/cli.md#full-change-review)). Current failures take precedence over an open review. JSON output carries a three-valued `verdict` (`PASS`/`FAIL`/`INCONCLUSIVE`); `passed` is `true` only on an effective `PASS` and reflects `--strict`.

### What-if: check a hypothesis without touching the spec

A patch is a standalone file whose objects are added on top of the model for one
run. It must reference the spec's objects to build predicates over them; the
loaded spec's entry module is always importable under the stable alias
`analint_spec`, regardless of whether the spec is a package or a single file:

```python
# /tmp/hypothesis.py
from analint import Invariant
from analint_spec import Board          # the loaded spec, by stable alias

max_two = Invariant(Board.card_count <= 2, label="At most 2 cards per board")
```

```
analint check . --what-if /tmp/hypothesis.py
  FAIL  archive-card/happy
         ↳  INVARIANT failed: At most 2 cards per board
```

(A packaged spec can also be imported by its real package name, e.g.
`from myproject.entities import Board`, but `analint_spec` works for every
layout, including single-file specs.)

### MCP server (for AI agents)

```bash
pip install analint[mcp]
analint-mcp        # stdio MCP server: check, show, refs, impact, explore, trace
```

The six tools share their core with the CLI. Use [`refs`](docs/cli.md#refs) to
find readers, writers and assertions in the current model. Use `impact` to
compare source references with a Git base. Inspect `loop_review` and
`statement_review` for edits to module-level statements. Compare loaded IDs and generated examples before and
after editing, then run `check` to verify the model.

`trace` accepts query and invariant ids. Its `analint.trace/v1` result identifies
the target with `query` or `invariant`, then reports the root, action steps with
field changes, and final state. A property without a witness returns
`witness: null` and its status; an initial-state violation has a root and zero
steps. Query and invariant ids must be distinct for tracing.

### Agent Skill

The portable [`analint` Agent Skill](https://github.com/angru/analint/tree/main/skills/analint)
teaches coding agents the `show → refs → what-if → apply → check` workflow
without requiring MCP. Install that directory with your agent client's normal
skill installer; the CLI remains the execution layer.

```bash
gh skill preview angru/analint analint@main
gh skill install angru/analint analint@main
```

---

## What the linter checks

### Structural

- Missing/duplicate ids; duplicate class names from double imports
- Predicates reference registered entities/events and existing fields
- Event payload bindings: fields exist, annotation types match
- Two effects on the same field (simultaneity violation)
- Field constraints on construction and after effects
- Transitions out of `terminal` states
- Scenario `given` covers the entities the action references (warning)
- Scenario `given` states reachable from the lifecycle initial state (warning)
- Actions without scenarios (warning); files not imported by the entry point (warning)

### Scenario execution

1. **Invariants** and **pre** — checked against `given`
2. **Terminal guard** — an entity in a terminal lifecycle state must not be modified
3. **Effects** applied simultaneously → post-state
4. **post**, invariants, and field constraints — checked against the post-state
5. **then** (`Assert`, `Emitted`) — checked against the post-state

If `expected=Expect.FAIL`: the scenario passes when steps 1–2 block the action.

### Reachability (queries)

BFS over all reachable states; every query answers with a trace of action ids:

- `Reachable(p)` — a witness path exists / FAIL with "explored all N states"
- `Unreachable(p)` — regression guard; FAIL shows the counterexample path
- `AlwaysHolds(p)` — invariant over the whole space, not just scenarios
- `NoDeadEnd(goal)` — softlock detector: a reachable state from which the goal is gone
- `DeadActions()` — actions never enabled in any reachable state
- en route: invariant violations and undeclared lifecycle transitions, with traces

---

## Examples

| Example | What it shows |
|---|---|
| [`examples/ecommerce/`](https://github.com/angru/analint/blob/main/examples/ecommerce/spec.py) | Single file: invariants, pre/post, effects, payload-bound events, Reachable with `given` |
| [`examples/taskboard/`](https://github.com/angru/analint/tree/main/examples/taskboard) | Multi-file spec: 7 entities, 8 actions, 16 scenarios, lifecycles with terminal states, event-driven actions |
| [`examples/cloak/`](https://github.com/angru/analint/blob/main/examples/cloak/spec.py) | A text-adventure game as a verifiable spec: the engine finds the walkthrough (`Reachable(WON)`), proves you can't get stuck (`NoDeadEnd`) |
| [`examples/trollbridge/`](https://github.com/angru/analint/blob/main/examples/trollbridge/spec.py) | **Deliberately broken**: all scenarios green, but the engine finds an economy softlock and an unmodelled death — bugs example-based testing cannot see |
| [`examples/fulfillment/`](https://github.com/angru/analint/tree/main/examples/fulfillment) | An order-fulfillment **saga** as a pure domain model: 16 actions with compensations for every failure; `NoDeadEnd` proves no reachable state is a dead end — a clean settlement stays reachable from every state (recoverability, not a guarantee that every run finishes) |
| [`examples/coin/`](https://github.com/angru/analint/blob/main/examples/coin/spec.py) | A line-by-line translation of **Quint's flagship tutorial** (the Solidity subcurrency) — reproduces the supply-overflow violation from the Quint lesson with a trace; see `research/15` for the honest comparison |
| [`examples/branch_protection/`](https://github.com/angru/analint/blob/main/examples/branch_protection/README.md) | First **external evidence model**: GitHub protected-branch PR policy, proven unbypassable across every action order; measured requirement-change series (`research/23`) |
| [`examples/oauth/`](https://github.com/angru/analint/blob/main/examples/oauth/README.md) | Second **external evidence model**: OAuth 2.0 auth-code + PKCE — two clients, relational token provenance, replay revocation; explicit multi-file `Contract` split + a Quint port (`research/24`) |
| [`examples/mafia/`](https://github.com/angru/analint/blob/main/examples/mafia/README.md) | **Mafia/Werewolf** from Quint: the citizens cannot win under *every* nondeterministic role assignment (declarative `Initial`, role-generic `Param` actions; `research/16`) |
| [`examples/sunless_crypt/`](https://github.com/angru/analint/blob/main/examples/sunless_crypt/README.md) | A dungeon crawl that is both **checked and played**: the same spec is verified by `analint check` and run as a text game by `examples/play.py` (`research/21`) |
| [`examples/k8s_replicaset/`](https://github.com/angru/analint/blob/main/examples/k8s_replicaset/README.md) | The **project-sized dogfood**: a Kubernetes ReplicaSet reconciling Pods under a count/pods ResourceQuota — multiplicity + presence + `Count` + `ownerReference` provenance, reachability/safety only (liveness deliberately out of scope; `research/26` §P4.5) |
| [`examples/broker/`](https://github.com/angru/analint/blob/main/examples/broker/README.md) | The **scaling benchmark**: a generic retail broker (client verification, trading accounts, payments) as one `Contract` per process — independent processes stay on small slices (22 states) while the coupled money model needs ~16k; measured change series (`research/34`) |

---

## Status

This checkout targets **0.18.0**. The engine and CLI have regression and backend
conformance tests, but the API is not yet frozen and may change before `1.0` —
pin a version if you depend on it.

analint performs **bounded reachability** over a finite state graph. It checks
safety and reachability — invariants, `Reachable`, `NoDeadEnd`, dead actions — and
returns an honest completeness verdict, preferring `INCONCLUSIVE` / `NOT_CHECKED`
over a silent pass. It deliberately does **not** model liveness or temporal
"eventually" properties; that is a scope boundary, not a defect.

## Contributing

See [CONTRIBUTING.md](https://github.com/angru/analint/blob/main/CONTRIBUTING.md) for development setup, running the tests,
and the review-gated workflow.

## License

[MIT](https://github.com/angru/analint/blob/main/LICENSE) © angru
