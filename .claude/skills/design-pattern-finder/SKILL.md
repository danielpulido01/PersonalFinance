---
name: design-pattern-finder
description: Choose which design pattern, if any, fits a problem, then load only that pattern's skill. Use before any pattern-* skill whenever the pattern is not already named - "which pattern should I use", "how should I structure this", growing if/elif chains, subclass explosions, duplicated workflows, tangled dependencies, or refactoring for extensibility.
---

# Design pattern finder

Pick a pattern from this page alone, then load **one** `pattern-*` skill. Do not open the others to compare them; the tables here exist to avoid that cost.

## 1. State the problem
Read the relevant code, then complete this sentence: "**___** keeps changing (or repeating), and today that forces us to edit **___**."

If you cannot fill it in from code or stated requirements, there is no demonstrated need yet. Recommend the plain solution and stop.

## 2. Try without a pattern
A pattern has to earn its extra indirection. Stop here if one of these solves it:

| Situation | Plain solution |
|---|---|
| Two or three short, stable branches | Keep the `if` |
| Variants differ only in data (limits, rates, labels), even if evaluated in order | Parameter, dict or ordered table |
| The only problem is choosing a class from a value | Factory function or dict of constructors (also the usual way to select a Strategy or Adapter) |
| Many optional constructor arguments | Keyword arguments, dataclass, options object |
| Only one implementation exists, with no test seam needed | Concrete class |
| Repeated code, with no variation or one varying step | Extract a function; pass the varying step as a callable |
| One event with one known reaction | Direct call |
| Only the allowed status transitions differ, not behaviour | Enum plus transition table |
| Caching inside one class you own | Cache in that method |

## 3. Match the symptom

**Creating objects**

| Symptom | Skill |
|---|---|
| A shared workflow must create a different product in each subclass | `pattern-factory-method` |
| Several products must come from the same family and never mix | `pattern-abstract-factory` |
| Construction has many steps, or rules across fields | `pattern-builder` |
| Need copies or variations of a configured object | `pattern-prototype` |
| Exactly one instance per process | `pattern-singleton` |

**Structuring objects**

| Symptom | Skill |
|---|---|
| Useful class or API, wrong interface | `pattern-adapter` |
| Subclasses multiply across two independent dimensions | `pattern-bridge` |
| Items and nested groups need the same treatment | `pattern-composite` |
| Optional behaviours stack in different combinations | `pattern-decorator` |
| Callers repeat a multi-step use of a subsystem | `pattern-facade` |
| Measured memory problem from repeated data in many objects | `pattern-flyweight` |
| Access needs caching, lazy loading or permission checks, with the same interface | `pattern-proxy` |

**Behaviour and communication**

| Symptom | Skill |
|---|---|
| Ordered handlers; one may handle or stop the request | `pattern-chain-of-responsibility` |
| Actions must be queued, logged, retried or undone | `pattern-command` |
| Callers know too much about paging or traversal | `pattern-iterator` |
| Components all call each other | `pattern-mediator` |
| Need snapshots, checkpoints or restore | `pattern-memento` |
| One event, a changing set of independent reactions | `pattern-observer` |
| Many methods branch on the same status field | `pattern-state` |
| Interchangeable algorithms for one task | `pattern-strategy` |
| Same procedure everywhere, a few steps differ | `pattern-template-method` |
| Stable set of types, growing number of operations | `pattern-visitor` |

## 4. Settle close calls

| Between | Ask |
|---|---|
| Strategy / State | Does the caller or configuration choose (Strategy), or does the object move itself between behaviours (State)? |
| Strategy / Template Method | Whole algorithm swapped by composition (Strategy), or fixed skeleton with several steps overridden (Template Method)? |
| Strategy / Bridge | One varying dimension (Strategy) or two (Bridge)? |
| Strategy / Command | *How* to do a task (Strategy), or a request to store and run later (Command)? |
| Adapter / Facade | Convert one existing interface (Adapter), or simplify many parts (Facade)? |
| Adapter / Decorator / Proxy | Interface changes (Adapter); same interface, adds behaviour (Decorator); same interface, controls whether the target is reached, as caching does (Proxy)? |
| Decorator / Chain of Responsibility | Every layer delegates (Decorator), or a link may stop the request (Chain)? |
| Chain of Responsibility / table | Do the handlers have different logic (Chain), or only different limits (ordered table)? |
| Facade / Mediator | Callers use the parts one way (Facade), or the parts coordinate with each other (Mediator)? |
| Mediator / Observer | A hub that knows the rules (Mediator), or a publisher unaware of its listeners (Observer)? |
| Command / Memento | Undo by reversing the operation (Command), or by restoring saved state (Memento)? |
| Factory Method / Abstract Factory | One product (Factory Method), or a matching set (Abstract Factory)? |
| Composite / Visitor | Need the tree itself (Composite), or more operations over an existing one (Visitor)? They combine well. |
| Flyweight / Singleton | One shared instance per distinct value (Flyweight), or one in total (Singleton)? |

If two still fit, take the one that adds fewer types. If the problem really has two parts, solve the main one first and add a second pattern only if a need remains.

## 5. Check the codebase
Search for an existing solution to the same kind of problem and extend it, because consistency is worth more than a textbook version. Look for `Protocol`, `ABC`, `Registry`, `Provider`, `Adapter` and `can_transition`, and read the project's CLAUDE.md for rules that limit the design.

## 6. Decide and hand over
Report briefly:

```
Problem: <the sentence from step 1>
Choice: <pattern, or "no pattern: <plain solution>">
Why: <the evidence in this code>
Rejected: <closest alternative, and why not>
```

If a pattern was chosen, load that skill with the Skill tool and implement it. If the tool is unavailable, read `../<skill-name>/SKILL.md` relative to this file. If the user asked only for advice, stop after the report.

## Examples
- *"Each new bank adds an `elif` to `parse_statement()`, and each branch turns that bank's file into our rows."* Incompatible sources, one target interface: `pattern-adapter`, selected by a factory function.
- *"`Order.pay()`, `ship()` and `cancel()` all start with `if self.status == ...`."* `pattern-state`. If only the legal transitions differ, use an enum and a transition table.
- *"Should we put an interface over our only email sender?"* No pattern, unless tests need a seam.

The catalog behind these skills: https://refactoring.guru/design-patterns/catalog
