# Design a memory for your job

Fill in one line per question.

| Question | Example: trading desk | Example: day to day | Yours |
|---|---|---|---|
| What is it for? | A better call before a trade | Not explaining yourself twice | |
| What gets saved? | Setup, prediction, grade, lesson | Preferences and rules | |
| Who writes it? | A coach agent owns the lessons | The AI notes it, you approve rules | |
| When is it read? | Planning, and before arming a trade | Every chat, plus by topic | |
| What earns trust? | A tracked idea has to beat luck | Said twice, then it asks | |

## File or database?

Use files unless you answer yes to one of these.

- [ ] Do several people or agents write to the same memory?
- [ ] Do you need to count or compare results over time?
- [ ] Must a record be locked once written?
- [ ] Does live data feed into it?

## Do you need a vector database?

Probably not. Add one only if this is true:

- [ ] Your notes are too big for the AI to read, and labels or word search cannot find the right ones.

## Your first file

Five to ten lines: who you are, how you want answers, what never to do. Then add:

```
When I correct you or state a preference I have stated before, ask
"Want me to make this a rule?" Add it only if I say yes.
```

Free folder version: https://github.com/imranchatur-cpu/memory-spine

Lift Off AI, liftoffai.substack.com
