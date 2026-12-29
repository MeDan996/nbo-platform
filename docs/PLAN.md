# Plan: from here to four NBO rounds

Written 24 Dec 2026. The tasks are issues #56 to #95 in the **production** Issues panel. The
panel is the place for their text and status; this file explains the order and the numbers
behind it. The four modules are described in [AGENTS.md](../AGENTS.md).

## The rounds

Given by the owner on 24 Dec 2026. All students are from Kyrgyzstan.

| Round | Students | Date | Length | Place |
| --- | --- | --- | --- | --- |
| 1 | up to 20,000 at the same time | open, #56 | open | open |
| 2 | half of round 1, up to 10,000 | open | open | open |
| 3 | at most 100 | open | open | open; a supervised room is recommended |
| 4 (final) | 25 | open | open | open; a supervised room is recommended |

## What these numbers mean

Rounds 1 and 2 are a problem of **scale**: the site must not fall over, and honest students
must not be locked out. Rounds 3 and 4 are a problem of **trust and care**: few students, high
stakes, best held in a room.

Measured on 24 Dec with one server process and Postgres on a 4-core machine that also ran the
test, 50 true/false questions. Rough figures, but the gaps are far larger than the error.
"Expected" assumes 3 hours and about 300 saves for each student.

| What | Today | Expected with 20,000 |
| --- | --- | --- |
| Saving an answer | 33 a second | about 550 a second, more at peaks |
| Checking the clock | 39 a second | 670 a second as the page works now |
| Batches of events | 60 a second | up to 2,000 a second as the page works now |
| Opening the exam page | 5 a second | 67 a second if all start within 5 minutes |
| Submitting | 35 ms for the first, 343 ms after 148 others | over 40 s for the last ones |
| Statistics of an exam | 25 s for 148 sittings, each time a result is opened | not possible |
| Rating of an exam | 4 s for 500 | about 2 hours |
| Exam events | 480 bytes each | 30 million rows, about 14 GB |

**Load test of 25 Dec** (#60, [report](loadtest/2026-12-25-baseline.md), [how to run it](LOADTEST.md)):
one process carries fewer than 1,000 students. It also found that about 40 requests at once
stopped the whole site for 30 seconds, and that saving had become slow; both are repaired.

More servers alone do not solve this: submitting, statistics and ratings grow with the square
of the number of students or load everything each time. Those are repaired first (#62, #63),
then the frequent requests are made small (#64, #65), then copies are added (#67).

Found by reading and testing the code, and more urgent than speed:

- Two students with the same phone model looked like one device, and only 3 accounts could
  start from one address (#61). Repaired on 24 Dec: neither refuses anyone now. Still to
  check in production: Administration, Networks must show your real address.
- Questions of a coming exam were offered in practice (#75). Mostly repaired on 24 Dec:
  questions are closed for practice until a reviewer opens them, and one on the paper of a
  coming exam cannot be opened. Left in #75: hide exam questions from other authors, and act
  when a question that is already open is put on a paper (now only a mark is shown).
- There is no way to recover a password (#74).

## Order

1. **Done 24 Dec:** the repair for lost answers and the new measurement are in production.
2. **Start now, in parallel:** the four decisions (#56 to #59), and
   #67 (several copies), because #66 waits for the decision #57. #60 to #65, #68, #69, #70, #75, #79 and #80 are done; of #67 the test on Railway is left, of #76 the plan of topics (#56), #84 waits
   for the owner's word. The large load test comes with #67.
3. **Before round 1:** everything marked "Round 1" below, ending with the two rehearsals
   (#78). Round 1 goes ahead only if the rehearsals pass.
4. **Between rounds 1 and 2:** the flags run quietly on round 1 and their limits are set
   from it (#85, #86); the committee is trained on trial cases (#89).
5. **Before round 2:** who goes on (#87), the timeline, fair comparison of answers, the
   committee with appeal, and photographs if the legal answer allows them.
6. **Before round 3:** the supervised room and marking by people (#88).
7. Without a fixed round: question tools, advice, fair progress (#93 to #95).

If time before round 1 is short, cut in this order: equal versions of a paper (#77), then the
page "Where I stand" (#81), then the computed measures (#82, they can be computed later from
the stored events). **Do not cut** #60 to #71, #73 to #75 or #78. If the load test target cannot
be reached, hold round 1 in several groups with different papers.

## Decided by the owner

- **29 Dec, what is public (part of #59):** anyone may see results by topic. Of a student only the
  username is shown, never name, school or grade (#80).
- **29 Dec, how students join (part of #59):** the government sends a CSV file with all details, so
  registration is in bulk from a file (#73). The owner will send an example. Wait for it before
  building the import. Whether students can also register by themselves is still open.

## Recommendations that still need a yes

- **No camera in round 1.** 20,000 consents and 200,000 photographs (about 10 GB) buy little:
  half of the students go on anyway, and no committee can look at them. Use the camera in
  round 2, and a supervised room in rounds 3 and 4.
- **One start time, spread over about a minute,** with equal time for everyone.
- **Nothing is voided automatically,** in any round.

## Tasks

### Decisions

| Issue | Task | Needed for | Do first |
| --- | --- | --- | --- |
| #56 | Decision: dates, length and format of the four rounds | Round 1 | - |
| #57 | Decision: consent, privacy and the camera | Round 1 | - |
| #58 | Decision: the committee and its rules | Round 2 | - |
| #59 | Decision: how students join, regions, and what is public | Round 1 | - |

### Carry 20,000 students

| Issue | Task | Needed for | Do first |
| --- | --- | --- | --- |
| #60 | Load test that imitates a whole round | Round 1 | - |
| #61 | Honest students would be refused at the start | Round 1 | - |
| #62 | Submitting gets slower with every student who has finished | Round 1 | #60 |
| #63 | Results, ranks and ratings for 20,000 students | Round 1 | #60, #62 |
| #64 | Prepare the exam paper once and serve it from a cache | Round 1 | #60 |
| #65 | One small, fast request for saving during the exam | Round 1 | #60, #64 |
| #66 | Store exam events in little space | Round 1 | #65, #57 |
| #67 | Run several copies of the site at the same time | Round 1 | #60 |
| #68 | Survive the rush at the start and at the end | Round 1 | #64, #65 |
| #69 | Keep answers safe on a poor connection | Round 1 | #65 |
| #70 | Control panel for the day of the exam | Round 1 | #65 |
| #71 | Backups and a plan for when something breaks | Round 1 | #67 |
| #78 | Two rehearsals before round 1 | Round 1 | #61, #62, #63, #64, #65, #67, #68, #69, #70, #71, #73, #74, #75 |

### Students and rounds

| Issue | Task | Needed for | Do first |
| --- | --- | --- | --- |
| #72 | Regions, districts and a clean list of schools | Round 1 | #59 |
| #73 | Register 20,000 students | Round 1 | #72, #57, #59 |
| #74 | Forgotten passwords and safe sign-in | Round 1 | #73 |
| #87 | Join the four rounds together and choose who goes on | Round 2 | #56, #63 |
| #88 | Rounds 3 and 4 in a supervised room, with written answers | Rounds 3 and 4 | #56, #87, #70 |

### Exam papers

| Issue | Task | Needed for | Do first |
| --- | --- | --- | --- |
| #75 | Questions of a coming exam appear in practice | Round 1 | - |
| #76 | Plan a paper and check that it is ready | Round 1 | #56, #75 |
| #77 | Several equal versions of a paper | Round 1 | #76, #64 |
| #93 | Finish the question tools | No fixed round | #56 |

### Measures and flags

| Issue | Task | Needed for | Do first |
| --- | --- | --- | --- |
| #82 | Compute measures from the record of an exam | Round 1 | #62, #66 |
| #83 | Show one sitting as a timeline | Round 2 | #82 |
| #84 | Find students with the same answers, fairly | Round 2 | #62, #82 |
| #85 | Order sittings by priority for review | Round 2 | #82, #84, #58 |
| #86 | Test the signs on known honest and known dishonest sittings | Round 2 | #82, #78 |

### Committee and photographs

| Issue | Task | Needed for | Do first |
| --- | --- | --- | --- |
| #89 | Committee: cases, two opinions, decision | Round 2 | #58, #83 |
| #90 | The student can answer and appeal | Round 2 | #89, #87 |
| #91 | Photographs: private storage, viewing and deletion | Round 2 | #57, #89 |
| #92 | Photographs: consent, camera check and taking them | Round 2 | #57, #65, #69, #91 |

### Results for students

| Issue | Task | Needed for | Do first |
| --- | --- | --- | --- |
| #79 | Correct the figures that statistics are built on | Round 1 | #63 |
| #80 | Public profiles show a student's results to anyone | Round 1 | #59 |
| #81 | Page 'Where I stand' | Round 1 | #72, #63, #79, #80 |
| #94 | Advice: what to work on next | No fixed round | #79, #75 |
| #95 | Fair progress between easy and hard exams | No fixed round | #79, #76 |
