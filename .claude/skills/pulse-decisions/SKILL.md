---
name: pulse-decisions
description: Takes a problem apart before anything is proposed for Pulse - one problem with its evidence, what happens today, each decision sorted into engineering, product, commercial or a default, every number with its kind and source, the case against the recommendation, promises to customers last - and holds the template and check for a question to the owner. Use before writing any proposal, recommendation, limit, quota, threshold, default, design option or question to the owner, however small ("what should we do about", "propose a fix", "what limit", "which default", "write the options", "ask the owner"). Not for the independent design review or the contract (pulse-workflow), which start from this skill's output.
metadata:
  sources: [AGENTS.md]
---

# Taking a decision apart

The mistake this prevents: one recommendation that holds a problem, a mechanism, a change customers notice, a plan
limit and a number, and asks for one yes. Whoever says yes has then approved things they never saw.

Do the steps in order and write each one's result down before starting the next: the sheet goes into the design doc,
the plan or the handoff, and the question to the owner is cut from it at the end. A small decision has a short sheet,
not a skipped step. `references/example.md` shows one subject done badly, then well.

## 1. One problem, with its evidence

- Write who is hurt, what they notice and how often, in one or two sentences without a mechanism in them. "We have no
  cache" is a missing mechanism, not a problem.
- Say what shows that it happens: measured, seen in operation, reported, read in the code, or assumed. When it is only
  possible, not seen, say that and name the cheapest check that would settle it.
- If one part would remain after the other is fully fixed, they are two problems. One sheet each.

## 2. What happens today

- Follow one concrete case through the code at a named commit, from its start to what the customer sees.
- List each limit on that path with its place (`file:line`) and **what it is there for**: protects a resource, stops
  abuse, repeats a provider's limit, or is an allowance of the product. No recorded reason: write "unknown". One number
  doing two of these jobs is two limits.
- Follow the awkward states too: work that waited until it no longer matters, two opposite events both waiting,
  something urgent that arrives behind a backlog, a dependency that comes back after a failure. Each one whose outcome
  a customer would notice becomes a row in step 3, also when the answer is to leave it as it is.
- Write what the docs already promise about this path.

## 3. Sort every decision

One row per choice, including those a mechanism makes silently (what is merged, dropped, reordered or late):
`decision | kind | who decides | needs first`.

| Kind | How to tell | What you do |
|---|---|---|
| Engineering | Outside, nobody can tell which option was taken, except that it is correct, faster or cheaper | Decide it on evidence and report it. It goes to the owner only when AGENTS.md says to escalate |
| Product and customer experience | A customer would notice: what arrives, when, how often, in which order, what is lost, what they can set | Options and a recommendation; the owner decides |
| Commercial | The answer could differ by who pays: plans, quotas, allowances, prices | Name it under "not decided here". No recommendation, code or default settles it |
| Default | A starting value someone can change, or a constant | It has the kind of what it changes; its number goes through step 4 |

- A row that fits two kinds is two decisions: split it. "Merge the messages to save work" is how work is done
  (engineering) and what people receive (product).
- Look first for the engineering option that changes nothing customers see. If it solves step 1's problem, the product
  change is not part of the fix; propose it on its own merits or not at all.
- "Needs first" names the rows that must be settled before this one. Engineering rows that need no answer go on
  without waiting for one.

## 4. Give every number its kind and source

Every number in the text, those you keep included. A number that fits no kind is taken out or marked provisional.

| Kind | Write with it |
|---|---|
| Existing setting | `file:line`, and the reason it was chosen, if recorded. Being there does not justify it |
| Outside limit | The provider's or standard's document, and for which account or version it holds |
| Measured | Commit, workload, and the conditions it does not cover |
| Simulated | Every assumption, and which of them nobody has measured. A good result under an assumption is no evidence for the assumption |
| Provisional | Why this size, what goes wrong at half and at double, and the measurement that would replace it |

Show what a limit adds up to: per month, over many monitors and organizations.

## 5. Argue against your recommendation

- Walk step 2's case, awkward states included, through the proposal. A mechanism that sounds right may leave the case
  as it was.
- Write the strongest case for doing nothing, for a smaller change, and for the evidence being wrong. If one of them
  wins, change the recommendation; if not, the best of them becomes "what would make this wrong".
- Say what gets worse, and for whom. For each cost, look for the variant without it (a limit that applies only while
  others wait, say): it is an option too, or the reason it isn't is written down.

## 6. Promises to customers, last

What the system does, what it guarantees and under which conditions, and what we tell customers are three things. Write
the third only from what a test or measurement has proven, as a decision of its own for the owner. Nothing proven yet:
write "no promise proposed" and what would have to be proven. What another product promises proves nothing about its
mechanism, nor about ours.

## 7. Ask the owner

Ask only what is theirs: product rows, and what AGENTS.md says to escalate. One question holds one decision. Several
questions may go in one message when each can be answered alone.

```markdown
**<The decision, as one question>**
Example: <one concrete case, with what the customer sees>
Today: <what happens now>
Options:
- A. <what the customer sees>. Gives: <...>. Costs: <...>.
- B. <...>
Evidence: <each fact and number with its kind and source>
Recommendation: <one option, and why>
What would make this wrong: <the best argument against it, and what would show it>
Needs first / decides also: <other decisions it depends on or limits, or "none">
```

After the questions, and apart from them, one line each: what we decided ourselves (not a request); what stays as it
is although customers notice it (step 2's awkward states); what is not decided here (commercial matters, promises).

**Before sending**, answer each of these; a yes means it isn't ready:

1. Could the owner say yes to one part and no to another? Then it is several questions.
2. Is there a number without its kind and source?
3. Would the answer differ for a customer who pays more? A commercial matter is hidden in it: take it out and name it.
4. Does it ask permission for something the evidence settles? Decide it and report it.
5. Does it name a mechanism (a queue, a cache, a merge) without saying what the customer will notice?
6. Does the recommendation depend on a fact we could check ourselves? Check it first, or say why it can't be checked.
7. Does it promise customers something no test or measurement has proven?
8. Does the message end by asking for approval of the whole ("shall we go ahead")? Each question ends in its own.
