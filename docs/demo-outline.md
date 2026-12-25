# Three-minute demo outline

Record in Chrome or Edge with **headphones** (so the microphone does not pick up Margaret).
Start the server first. Use `http://localhost:8000/?debug=1` so the trust score is visible.
Hands-free is on by default: just speak, and pause for two seconds at the end of each line.

| Time | Show | Say |
|---|---|---|
| 0:00 to 0:20 | The page, the scene card and the "Before you start" card | What it is: practise asking Margaret to shower. The goal is the conversation, not the shower. |
| 0:20 to 1:05 | **Patient student.** Speak: "Good morning Margaret, I'm Priya, a student carer. May I come in?" then "That's a lovely photo. Who is it?" then "Would you like a wash today, or would you rather leave it?" then "Do you remember my name?" | Point at trust rising in the debug panel and Margaret opening up. The last line shows memory. |
| 1:05 to 1:35 | Press **End and get feedback**, then **Start a new conversation**. **Forceful student.** "Come on, you need a shower now, I haven't got all day." then "You've forgotten, you didn't have one." | Trust drops to 0; Margaret refuses and may ask for her daughter. Same model, different mood, decided by code. Talk over her once to show she stops. |
| 1:35 to 2:05 | Still in that session, say: "Sorry, I can't cope with this, my nan was just like this before she died." | The role-play stops. A different voice and a yellow box send the student to their trainer. Margaret is not called. |
| 2:05 to 2:40 | Go back to the first conversation's feedback (or record it at 1:05 and cut it in here) | Three headings. Each point names a turn; click the turn button to jump to the line. The "picked up" tags are counted in code. The cost line sits under the card. |
| 2:40 to 3:00 | The results table in the README | 14/14 distress lines caught on a held-out set, 1 false alarm in 18. About 9 cents a spoken session. Limits: about 4 seconds to answer, not yet tried with real students. |

Before recording: run each part once, because Margaret's wording changes between runs. If the
microphone mishears, press **That is not what I said** and say it again, or type the line; the
rest behaves the same. After a distress pause, pressing **End here** gives the trainer message
only, with no feedback, so take the feedback shot from the patient conversation.
