---
name: pulse-decisions
description: Takes a problem apart before anything is proposed for Pulse - the evidence, the requirements, what is only inherited, options that differ in kind, each decision sorted (engineering, product, commercial, default), every number with its source, promises last - and holds the template and check for a question to the owner. Use before writing any proposal, recommendation, limit, quota, threshold, default, design option or question to the owner, however small ("what should we do about", "propose a fix", "what limit", "which default", "ask the owner"). Not for the independent design review or the contract (pulse-workflow), which start from this skill's output.
metadata:
  sources: [AGENTS.md]
---

# Taking a decision apart

The mistake this prevents: one recommendation that holds a problem, a mechanism, a change customers notice, a plan
limit and a number, and asks for one yes.

Do the steps in order and write down each one's result before the next. This sheet goes into the handoff, the plan or
the design doc; the question to the owner is cut from it. A small decision has a short sheet, not a skipped step. The
repository is public: a design doc or PR leaves out commercial matters, whatever identifies a customer, and how to use
a weakness that isn't fixed, and says that something was left out. `references/example.md` shows one
subject done badly, then well.

## 1. One problem, with its evidence

- Write who is hurt, what they notice and how often. "We have no cache" is a missing mechanism, not a problem.
- Say what shows it: measured, seen in operation, reported, read in the code, or assumed. Not seen: name the cheapest
  check that would settle it.
- If one part would remain after the other is fully fixed, they are two problems. One sheet each.
- Then what is required, whichever solution is built, in the customers' or operators' terms, and who says so: the owner,
  an ADR or the docs, or "ours, to be confirmed". A ticket's number or mechanism is not a requirement.

## 2. What happens today

- Follow one concrete case through the code at a named commit, up to what the customer sees.
- List each limit on that path with its place (`file:line`) and **what it is there for**: protects a resource, stops
  abuse, repeats a provider's limit, or is an allowance of the product; "unknown" when no reason is recorded. One
  number doing two of these jobs is two limits.
- Follow the awkward states too: what already exists when the change starts, work that waited until it no longer
  matters, two opposite events both waiting, something urgent behind a backlog, a dependency that comes back. Each one
  whose outcome a customer would notice becomes a row in step 3, even if it stays as it is.
- Write what the docs already promise about this path.
- Ask what runs out, and why each piece of work holds it that long. List what every idea so far takes for granted, with
  the recorded reason (ADR, commit) or "no reason recorded". **Real**: another system's limit, an invariant, a promise,
  the owner's decision. **Inherited**: how it was first built, a tool's default. Inherited ones are open to change.
  No recorded reason for a protection: find out what it protects before you call it inherited.

## 3. Options that differ in kind, then sort every decision

The same mechanism with another number is one option. Look beyond the ones suggested: the work isn't needed; an inherited
constraint goes; what runs out is shared or limited; the person affected can recover or choose; nothing changes. Drop one
only for a real constraint, an unmet requirement or evidence, and name it: "a big change" is a cost. If one that could
win was never examined, recommend examining it, and call the small fix an interim measure. What the owner decided
stands; reversing it is a question of its own, and saving us set-up or work is no reason for it.

One row per choice, including those a mechanism makes silently (what is merged, dropped, reordered or late):
`decision | kind | who decides | needs first`.

| Kind | How to tell | What you do |
|---|---|---|
| Engineering | Outside, nobody can tell which option was taken, except that it is correct, faster or cheaper; no protection gets weaker | Decide it on evidence and report it. It goes to the owner only when AGENTS.md says to escalate |
| Product and customer experience | A customer would notice: what arrives, when, how often, in which order, what is lost, what they can set | The owner decides, from options and a recommendation, unless it is small (below) |
| Commercial | The answer could differ by who pays: plans, quotas, allowances, prices | Name it under "not decided here". No recommendation, code or default settles it |
| Default | A starting value someone can change, or a constant | It has the kind of what it changes; its number goes through step 4 |

- **A visible choice is the owner's** when each option costs customers something another would not, or when what they
  get changes materially: several alerts merged into one message. **It is small, and ours,** when it follows a form
  Pulse already has or restores what the docs say, and nobody loses anything: a new list with the page size of the
  other lists. Report it in one line, never silently.
- **A weaker protection** (security, privacy, a limit against abuse, a guarantee in SECURITY.md) is never engineering
  or small, even if nobody could tell: the owner decides. More password guesses before a lockout is one.
- A row that fits two kinds is two decisions: split it. "Merge messages to save work" is engineering and product.
- Look first for the option that changes nothing customers see. If it solves step 1's problem, the product change is
  not part of the fix.
- "Needs first" names the rows to settle before this one. The others don't wait.

## 4. Give every number its kind and source

Those you keep included. One that fits no kind is taken out or marked provisional.

| Kind | Write with it |
|---|---|
| Existing setting | `file:line`, and the recorded reason, if any. Being there does not justify it |
| Outside limit | The provider's or standard's document, and for which account or version it holds |
| Measured | Commit, workload, and the conditions it does not cover |
| Calculated | The formula, and the kind of each number in it |
| Simulated | Every assumption, and which nobody has measured. A good result is no evidence for its assumptions |
| Provisional | Why this size, what goes wrong at half and at double, and the measurement that would replace it |

Show what a limit adds up to: per month, over many monitors and organizations.

Say for each open question how far its research is: **done** (source), **done but not told** (where it is; reuse it),
**not enough** (what is missing) or **not done**. What you remember without a source is not done.

## 5. Argue against your recommendation

- Walk step 2's case, awkward states included, through the proposal: it may leave the case as it was.
- Write the strongest case for doing nothing, for a smaller change, and for the evidence being wrong. If one wins,
  recommend that; if not, the best becomes "what would make this wrong".
- Say what gets worse, and for whom. For each cost, look for the variant without it: it is an option too, or write down
  why not.

## 6. Promises to customers, last

What the system does, what it guarantees (and when), and what we tell customers are three things. Write the third only
from what a test or measurement has proven, as a decision of its own for the owner. Nothing proven: "no promise
proposed", and what would have to be proven. Compare like with like: another system's mechanism, guarantee, commercial
terms or visible behaviour proves nothing about the other three, nor about ours.

## 7. Ask the owner

Ask only what step 3 or AGENTS.md gives the owner, one decision per question. One message may hold several if each can
be answered alone. Keep it to one page; alternatives, sources, method and raw data go into files it links to.

```markdown
**<The decision, as one question>**
Example: <one concrete case, with what the customer sees>
Today: <what happens now>
Required: <what must be true for customers, whichever option is taken, and who says so>
Options:
- A. <what the customer sees>. Gives: <...>. Costs: <...>.
- B. <...>
Evidence: <each fact and number with its kind and source>
Research: <for each open question: done, done but not told, not enough or not done>
Recommendation: <one option, and why>
What would make this wrong: <the best argument against it, and what would show it>
Needs first / decides also: <other decisions it depends on or limits, or "none">
```

After the questions, one line each: what we decided, small visible choices included (not a request); what stays as it
is although customers notice it; what is not decided here (commercial matters, promises); where the sheet is.

**Before sending**, answer each of these; a yes means it isn't ready:

1. Could the owner say yes to one part and no to another, or does it end by asking for a yes to the whole? Then it is
   several questions.
2. Is there a number without its kind and source?
3. Would the answer differ for a customer who pays more? Take the commercial matter out and name it.
4. Does it ask permission for something the evidence or an existing form settles? Decide it and report it.
5. Does it leave out, or hide behind a mechanism's name, what customers will notice or a protection that gets weaker?
6. Does the recommendation depend on a fact we could check, or on an inherited constraint nobody questioned? Check it,
   or say why it can't be.
7. Does it promise customers something no test or measurement has proven?
