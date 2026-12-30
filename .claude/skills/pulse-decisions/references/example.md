# One subject, badly and well

Invented, numbers included: a catalogue service for libraries, where staff upload lists of books as files.

## Bad

> Uploads keep failing. I propose that we check lines in batches, skip the wrong ones, and correct them ourselves for
> libraries on the large plan. That cuts failed uploads by 80%, and we can say that no upload fails any more. Go ahead?

One yes would take in five things: batches (engineering, needs no approval); books left out of the catalogue (product,
hidden in a fix); help for one plan (commercial); 80% (no source); "no upload fails" (a promise nothing proves).

## Well: the sheet

In the handoff; a public design doc leaves out row 3 and says that a row is missing.
**Problem.** Staff whose file has several wrong lines are refused once for each of them. Measured, below.
**Required** (ours, to be confirmed): after one upload they know everything they have to correct.
**Today** (read in the code, commit `4f1c2ab`). The check stops at the first wrong line, names it and saves nothing;
inherited, no reason recorded. A book that is already in the catalogue is updated, never added twice. No limit plays a
part; the help page is silent.
**Numbers.** 62 of 300 uploads refused, 41 of the 62 again at the next try, for another line. Measured: upload log, all
of March, commit `4f1c2ab`; not September, when schools upload most.
**Research.** Other catalogues: done. The two we compared refuse such files, naming every wrong line (their manuals).
**Against it.** Doing nothing is right if a second refusal is rare: it isn't. Next best: save the right lines (C below),
always or when staff ask for it: readers then meet half a list without knowing.

| # | Decision | Kind | Who decides | Needs first |
|---|---|---|---|---|
| 1 | Check the lines in batches, not one by one: same answer, fewer queries | Engineering | We do | None |
| 2 | What happens to a file with wrong lines | Product | The owner | None |
| 3 | Whether we correct files for some libraries | Commercial | The owner, not now | None |

## Well: the message

> **What should happen to an uploaded file that has wrong lines?**
> Example: several books in a librarian's file have no title.
> Today: the file is refused, naming only the first. They correct it and are refused for the next one.
> Required: after one upload they know everything they have to correct (ours, to be confirmed by you).
> Options:
> - A. As today. Gives: nothing changes for anyone. Costs: one more upload for every wrong line.
> - B. Refuse the file, naming every wrong line. Gives: one round of corrections. Costs: all the books wait for it;
>   if staff could save the right ones first, readers would meet the gaps of C.
> - C. Save the right lines, name the wrong ones. Gives: most books at once. Costs: readers don't see that some are missing.
>
> Evidence: 62 of 300 uploads were refused, 41 of them again at the next try (measured, upload log of March).
> Research: how other catalogues treat such files: done. The two we compared refuse them, naming every line (their manuals).
> Recommendation: B. It ends the repeated refusals, and readers never meet half a list.
> What would make this wrong: libraries that need most of the books the same day. The log can't show it; reports would.
> Needs first / decides also: none.
>
> Decided by us: lines are checked in batches, with the same answer.
> Not decided here: whether we correct files for some libraries; any promise about uploads. Sheet: the task's handoff.
