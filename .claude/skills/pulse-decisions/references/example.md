# One subject, badly and well

The subject is invented: a catalogue service for libraries, where staff export lists of books as files. So is every
number.

## Bad

> Exports are filling the disk. I propose that we compress them, delete them after 14 days and limit small libraries to
> 5 exports a day. That cuts disk use by about 80%, and we can tell customers that their exports are always available
> for 14 days. Shall I go ahead?

One yes would approve five things:

| In the text | What it is | What is wrong |
|---|---|---|
| Compress the files | Engineering | Needs no approval |
| Delete them | Product: a file someone relies on disappears | Hidden inside a disk fix; no other option shown |
| 14 days, 5 a day, 80% | Numbers | No source for any of them |
| "Small libraries" get less | Commercial | Settled in passing by a technical fix |
| "Always available" | A promise | Nothing proves it, and the daily limit was never needed to keep it |

## Well: the sheet

**Problem.** When the disk is full, every library's export fails until someone frees space. Seen in operation: twice,
on 3 and 19 March (error log). Nobody chose to keep files for ever; there is no code that deletes them.

**Today** (commit `4f1c2ab`). An export is written to the disk and linked in a mail; the link works as long as the
file exists. No limit on the path. A link whose file is gone answers "not found", without a reason. The help page says
"download your export from the link" and gives no duration.

**Decisions.**

| # | Decision | Kind | Who decides | Needs first |
|---|---|---|---|---|
| 1 | Store the files compressed | Engineering | We do | None |
| 2 | How long a finished export can be downloaded | Product | The owner | None; 1 changes only its cost |
| 3 | What someone sees who opens the link after that | Product | The owner; stays as it is until 5 | 2 |
| 4 | How the clean-up runs without blocking an export | Engineering | We do | 2 |
| 5 | What the help page says about duration | Promise | The owner | 2, and a test of 4 |
| 6 | Whether some libraries may export more than others | Commercial | The owner, not now | Not needed for this problem |

**Numbers.**

| Number | Kind | Source |
|---|---|---|
| 40 GB disk | Outside limit | The hosting contract's volume size |
| 31 GB of exports, growing 1.2 GB a day | Measured | `du` each night, 1 to 30 March; not the exam season |
| Files shrink to 22% | Measured | 200 files of March, `gzip -6` |
| 74 of 4,100 exports downloaded after 7 days, 6 after 30 | Measured | Access log, January to March; it can't show who wanted a file and gave up |
| 30 days | Provisional | See the question |

**Against it.** Is 1 enough alone? It changes nothing anyone sees, so it was tried first: the disk then lasts about 126
days instead of 8 ((40 − 6.8) / 0.26 against 9 / 1.2). Later, but still full, so 2 is needed. A bigger disk only moves
the date too. A daily limit doesn't help: growth has no end as long as nothing is deleted.

## Well: the message

> **How long should a finished export stay available for download?**
> Example: a librarian exports the summer list on 1 June and opens the link in the mail again on 5 July.
> Today: the link works for ever, until the disk is full; then every library's exports fail (3 and 19 March).
> Options:
> - A. 7 days. Gives: about 2 GB in use. Costs: 74 of the last 4,100 exports were still downloaded later than that.
> - B. 30 days. Gives: 6 of 4,100 downloaded later. Costs: about 8 GB of our 40.
> - C. Until the user deletes it. Gives: nothing disappears by surprise. Costs: the disk still fills, in about four
>   months, and users get a chore.
>
> Evidence: downloads from the access log, January to March; sizes measured in March, after compression. The 30 is
> provisional: at 15 days we save 4 GB we don't need, at 60 we use 16 GB.
> Recommendation: B. Space is not tight at 30 days, and almost nobody comes back later.
> What would make this wrong: libraries that keep the mail as their archive. The log would show downloads close to the
> 30th day.
> Needs first / decides also: none; the help page's wording follows once the clean-up is tested.
>
> Decided by us: exports are stored compressed; the clean-up runs apart from the exports.
> Stays as it is: a link whose file is gone says "not found", without a reason. We come back to it with the help page.
> Not decided here: whether some libraries may export more than others. This fix doesn't need it.
