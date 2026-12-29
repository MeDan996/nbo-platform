# The day of an exam

**Administration → Live** (`/admin/exams/<id>/live`) is the control panel. Only admins see it.

| You want to | Do this |
| --- | --- |
| Give a school more time | Extra time → One school → minutes. Its students see it within about 40 seconds |
| Give one student more time, also before the exam | Help a student → search → Give time |
| Undo a mistake | Extra time → Take back |
| Let a student go on who has handed in by mistake | Help a student → Reopen, and tell them to reload the page |
| Tell everybody something | Announcements, at least in Russian and Kyrgyz |

- Extra time also counts for students who start later, and goes beyond the closing time. Several
  entries add up. A school means the students who chose it **from the list**.
- Results stay hidden until the last student with extra time is done.
- A sitting cannot be reopened after the results are out or the exam was closed.
- "No sign for 2 minutes" means no connection, a closed page or a computer that is off. It is not
  a sign of cheating.
- Closing the exam while students are writing ends it for them. The site asks first.
- Every action is in the audit log.

## Alerts on phones

The panel always shows alerts. To get them in Telegram as well, once:

1. In Telegram write to `@BotFather`, send `/newbot`, and keep the token it gives you.
2. Make a group for the organisers and add the bot. Write `/start` in the group.
3. Open `https://api.telegram.org/bot<token>/getUpdates` in a browser and find `"chat":{"id":...}`.
   The number of a group begins with a minus.
4. In Railway, in the web service, set `NBO_ALERT_TELEGRAM_TOKEN` and `NBO_ALERT_TELEGRAM_CHATS`
   (several chats separated by commas). Never put the token in the repository or in an issue.
5. In the control panel press "Send a test message".

A message holds counts and names of schools, never of students. The same problem is told again
after 15 minutes at the earliest.

| Alert | When |
| --- | --- |
| Errors | 2% or more of the saves of the last 2 minutes failed |
| Slow | 10% or more took longer than a second |
| No contact | 20% or more of all writing students, at least 10 |
| No contact with a school | 60% or more of its students, if at least 5 are writing |

These limits are guesses until the rehearsals (#78). If the whole site is down it cannot send
anything: that needs a check from outside (#71).
