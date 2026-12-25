# Finding students with the same answers (issue #84), 26 December 2026

The old check counted matching wrong answers. In a true/false question two wrong answers are always
the same, so it named many pairs by chance, and it stopped at 300 sittings. The new one compares
every pair and takes into account how common each answer was and how able both students are. The
method is explained at the top of `app/services/similarity.py`.

All figures come from **imitated** students (`python -m loadtest.similarity`), made to be difficult:
different abilities, strong and weak topics, schools that teach some things wrongly, 15 common
misconceptions, guessing, a habit of saying "true", blanks, and 15% who did not finish. Real students
may differ. A copy here means that the answers to the given number of questions were taken from one
other student, with 3% slips; the rest is the copier's own.

## False alarms: nobody copied

| Students | Kind of paper | Exams | Exams with a flag | Pairs flagged |
| --- | --- | --- | --- | --- |
| 20,000 (200 million pairs) | 200 true/false statements | 4 | 1 | 1 |
| 20,000 | the same, easy | 4 | 1 | 1 |
| 20,000 | the same, hard | 4 | 0 | 0 |
| 20,000 | mixed: 100 statements, 25 choices, 5 numbers | 4 | 0 | 0 |
| 20,000 | 60 choices of one in four | 4 | 1 | 1 |
| 1,000 | true/false, easy, choices | 100 each | 7, 11, 15 | 7, 13, 15 |
| 300 | true/false, easy, hard, mixed, choices | 100 each | 1, 12, 0, 4, 10 | 1, 16, 0, 4, 13 |
| 100 | true/false, easy, hard, mixed, choices | 100 each | 2, 9, 1, 6, 5 | 2, 20, 1, 7, 6 |
| 25 | true/false, easy, choices | 100 each | 0, 3, 0 | 0, 3, 0 |

The limit aims at 6 in 100 exams with any flag. Easy papers and papers of choices only do worse, up
to 15 in 100. The most pairs in one such exam were 4.

## Copies found, 20,000 students

100 copied pairs in each exam. "Anywhere": two students of different schools. "One school": there are
fewer such pairs, so a lower limit does. No other pair was named in any of these exams.

| Paper | Where | 20 questions | 30 | 40 | 50 |
| --- | --- | --- | --- | --- | --- |
| True/false, 50 questions | anywhere | 13% | 63% | 92% | 100% |
| | one school | 25% | 87% | 98% | 100% |
| The same, hard | anywhere | 7% | 78% | 96% | 100% |
| | one school | 31% | 93% | 100% | 100% |
| The same, easy | anywhere | 2% | 29% | 64% | 83% |
| | one school | 15% | 44% | 77% | 93% |
| Mixed, 55 questions | anywhere | 1% | 26% | 69% | 93% |
| | one school | 5% | 44% | 85% | 96% |
| Choices, 60 questions | anywhere | 0% | 6% | 21% | 48% |
| | one school | 5% | 9% | 52% | 67% |

Single statements instead of whole questions, 200 in the paper: 30 copied, none found; 60, 1%
anywhere and 6% in one school; 90, 25% and 41%; 120, 68% and 81%.

In small exams with 200 statements, one copied pair in each of 60 exams, 30 questions copied: found in
27 of 60 exams with 25 students, 39 of 60 with 100, 48 of 60 with 300. With 45 questions: 34, 57, 59.

**Groups with one paper** (20,000 students, whole paper): all found in groups of 10, 50 and 200; 575
of 600; none of 1,500. In an exam of 50 students, groups of up to 5 are found, of 15 are not.

## What it cannot find

- **30 single statements** copied out of 200. Two honest students agree on more than half of the
  statements anyway, and among 200 million pairs there are many with 13 more by luck. This is a limit of
  the information, not only of the method: a second, almost ideal test (a likelihood ratio) found about
  as many copies in true/false and hard papers. In easy papers and papers of choices it would find 10 to
  20 more in 100 when most of the paper is copied. It was left out: a second rule, with its own errors.
- **Copying of right answers by strong students.** Two perfect papers agree completely and prove
  nothing. This is why the easy paper does worst.
- **Too many copies of one paper** (more than about 3% of all): then those answers are what is usual.
- Help that does not come from another student of the exam: a chatbot, a teacher, a leaked key.
- **Who** took answers from whom.

## Time and memory

20,000 sittings of 50 questions (a million answers) on Postgres, closed through the running site, with
the shared 4-core machine also busy with other work:

| | |
| --- | --- |
| Results ready (ranks and statistics, no ratings) | 2 s |
| Comparing and flagging (target: an hour) | 68 s, half of it deliberate pauses |
| Memory of the whole site process | 168 MB before, 451 MB at most |
| Home page while comparing, one visitor | median 16 ms, 95% under 64 ms, longest 267 ms |
| The same before | median 19 ms, 95% under 23 ms, longest 181 ms |

It uses one core. The site was killed in the middle of comparing and started again: the closing went
on by itself (its lease was ended by hand instead of waiting 5 minutes) and no flag was doubled.
