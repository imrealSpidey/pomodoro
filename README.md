# FMG Study Pomodoro & Daily Planner Bot (`experimental`)

A clean, distraction-free Discord bot built specifically for **FMG / NEET-PG exam preparation** on minimal-channel servers where students may be brand new to Discord.

No coins, shops, badges, XP levels, or rigid hourly bot timetables — just **shared & individual voice-channel Pomodoro timers**, **Join-to-Create personal study rooms**, a **human-first `/plan` Daily Task Checklist with 12:00 AM Sleep Guardrails**, **Quick `/mcq` Logging**, and **Per-Subject / Per-Topic Leaderboards**.

---

## Features at a Glance

- **Public + Join-to-Create Personal Study VCs**
  - Keep 1–2 public Pomodoro rooms (e.g., `Study Hall 50/10`) with **Individual** or **Synced Pod** timers, plus a `➕ Create Study Room` hub.
  - Joining the hub creates a personal VC with **1-click Friend Invites**, **Lock / Open Toggle**, and **Custom Focus/Break Timers**, and deletes itself cleanly when empty.
  - Live VC hours can be linked directly to a `/plan` task or saved as Free Study and allocated later via **♻️ Allot Free Time**.
  - **Optional Camera-Only Enforcement:** Admins can mark selected public rooms as **📹 Cam-Only** in `/setup` (with configurable grace period & optional exempt role), and personal room hosts can toggle **📹 Cam: ON/OFF** for accountability sessions.
  - Built-in **48 kHz voice chimes** (works without FFmpeg) and rate-limit-safe channel status names.
- **Per-Subject & Per-Topic Leaderboards (`/leaderboard`)**
  - Switch between **⏱️ Focused Hours**, **📝 MCQs Solved**, and **🎯 MCQ Accuracy %** (`≥ 10` MCQs) across **Today**, **This Week**, and **All-Time**.
  - Filter across **Overall**, any of the **19 MBBS/FMGE Subjects + `General / Mixed`**, or any **Syllabus / Custom Topic**.
  - Tracks strictly **Focus** time (breaks and idle time don't inflate focus stats).
- **Daily Greeting, 12:00 AM Sleep Guardrail & Opt-In Reminders**
  - Greets each student **once per day** on their first message or VC join after `4:00 AM` (configurable).
  - Sends a respectful **12:00 AM Sleep Nudge** to anyone active or studying in a VC past midnight (including silent VC members), with a 1-click **📆 Move Tasks to Tomorrow** button to protect an early-morning exam sleep cycle.
  - **Opt-In Task Reminders Only:** No unsolicited hourly nag pings — the bot only sends a private DM reminder if you both enable task reminders and choose a reminder time on a specific task.
- **Human-First Daily Task Checklist (`/plan`) & Quick MCQ Log (`/mcq`)**
  - **Manual Checklist (Today & Tomorrow):** Add timed or untimed tasks without rigid bot scheduling. Whenever Today's remaining timed workload + Pomodoro breaks projects past **12:00 AM**, `/plan` warns before adding and lets you move it to Tomorrow.
  - **Video Lectures:** Optional playback speed helper (`0.75x–2.0x`) and optional Notes Reading Time (`0m` by default unless configured).
  - **QBank / MCQs:** Select solving pace (Slow / Standard / Fast / Custom) or fixed duration, and log solved counts + accuracy from `/mcq`, `/plan`, or `#study-hub`.
  - **20 Standardized Subjects + Topics:** Includes 19 MBBS/FMGE subjects + `General / Mixed`, comprehensive NEET-PG/FMGE syllabus topics, and server-shared custom topics.
- **Unified Study Profile (`/profile`)**
  - Two-tab view (**📋 Today's Progress** and **📊 Stats & Breakdown**) combining daily goals, checklist progress, weekly/all-time hours, per-subject/topic breakdown, and MCQ accuracy — with **📤 Share Report** and **🔒 Privacy**.

---

## Quick Setup Guide (For Non-Tech-Savvy Server Owners)

### 1. Create Your Discord Bot Token
1. Go to the [Discord Developer Portal](https://discord.com/developers/applications) and click **New Application** (name it e.g. `FMG Study Clock`).
2. Open the **Bot** tab on the left:
   - Click **Reset Token** and copy your Bot Token.
   - *(Optional)* Under **Privileged Gateway Intents**, no privileged intents are strictly required for this bot to run!
3. Open the **OAuth2 → URL Generator** tab:
   - Check **`bot`** and **`applications.commands`**.
   - Under **Bot Permissions**, select:
     - `View Channels`
     - `Send Messages`
     - `Send Messages in Threads`
     - `Embed Links`
     - `Attach Files`
     - `Manage Messages`
     - `Manage Channels` *(needed for `/setup` auto-creation, Join-to-Create VCs, and VC timer status names)*
     - `Connect` & `Speak` *(needed for Focus/Break audio chimes)*
     - `Move Members` *(needed to move students into their newly created Join-to-Create VC)*
4. Copy the generated URL, paste it into your browser, and invite the bot to your Discord server.

### 2. Configure & Run Locally (Windows PowerShell)
```powershell
# 1. Create virtual environment & install dependencies
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt

# 2. Copy .env.example to .env and paste your Discord Bot Token
copy .env.example .env
notepad .env

# 3. Start the bot
.venv\Scripts\python.exe bot.py
```

*(Linux/macOS: replace `.venv\Scripts\python.exe` with `.venv/bin/python`.)*

### 3. First-Time Server Setup Inside Discord
Once the bot shows **Online** in your server:
1. Run `/setup` in any text channel.
2. Click **⚡ Quick Auto-Setup (Recommended)** — the bot automatically creates a clean minimal layout (`Study Hall` 50/10 VC, `➕ Create Study Room`, `#daily-checkin`, `#study-hub`) and pins starter buttons so students never need to type slash commands!
3. *(Optional)* Run `/readme` in a read-only welcome/guide channel to post a student-friendly **User Manual & FAQ** embed.

---

## Running Automated Tests
```powershell
.venv\Scripts\pytest.exe
```
