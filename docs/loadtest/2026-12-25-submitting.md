# Submitting an exam (issue #62), 25 December 2026

Submitting now only closes the sitting; marking follows in the background
(`app/services/marking.py`). Old and new code were run in turn on the same machine, 1,000
students, 60-minute exam of 17 questions, 60 times faster than life. The machine was about half
as fast as on the morning of the baseline, for both.

| Submitting, s | Median | 95% within |
| --- | --- | --- |
| Before, two runs | 8.0 and 5.8 | 11.1 and 8.3 |
| After, two runs | 0.8 and 0.8 | 1.4 and 1.6 |
| After, with 1,000 students already finished | 0.9 | 2.3 |

Saving an answer and opening the exam did not change. Closing one sitting without the web around
it takes 6 ms, for the first and for the 150th student. Marking one of 50 questions takes under
44 ms.

The server process was killed while it was marking 150 sittings: 110 were left. Two new
processes marked them at the same time. All marks were right, and every student's topic figures
were counted once.
