# FMG Study Pomodoro & Daily Planner Bot

A clean, distraction-free Discord bot built specifically for **FMG / medical exam preparation** (9–12 hours/day study routines) on minimal-channel servers where students may be brand new to Discord.

No coins, shops, badges, XP levels, or external PostgreSQL setup — just **shared voice-channel Pomodoro timers**, **Join-to-Create personal study rooms**, **Daily/Weekly/Total Focus Leaderboards**, and an **FMG Smart Daily Schedule & To-Do Planner**.

---

## Features at a Glance

- **Public + Join-to-Create Personal Study VCs**
  - Keep 1–2 public Pomodoro rooms (e.g., `Study Hall 50/10`) plus a `➕ Create Study Room` hub.
  - Joining the hub creates a personal VC with **1-click Friend Invites**, **Lock / Open Toggle**, and **Custom Focus/Break Timers**, and deletes itself cleanly when empty.
  - **Optional Camera-Only Enforcement:** Admins can mark selected public rooms as **📹 Cam-Only** in `/setup` (with configurable grace period & optional exempt role), and personal room hosts can toggle **📹 Cam: ON/OFF** for accountability sessions.
  - Built-in **48 kHz voice chimes** (works without FFmpeg) and rate-limit-safe channel status names.
- **Focused Hours & MCQ Leaderboards (`/leaderboard`)**
  - Separate tabs for **📅 Today Focused**, **📆 Weekly Focused**, **🏆 Total Focused**, and **🎯 MCQ Accuracy**.
  - Tracks strictly **Focus** time (breaks and idle time don't inflate focus stats).
- **Flexible Wake-Up Check-In & Running-Late Reminders**
  - Greets each student **once per day** on their first server activity after `4:00 AM` (configurable), asking for today's goals and planned start time.
  - Gentle reminders when someone is running late for their planned start time or scheduled task block (never interrupts if already studying in VC).
- **FMG Daily Agenda Planner & To-Do List (`/plan`)**
  - **Video Lectures:** Supports `0.75x`, `1.0x`, `1.25x`, `1.5x`, `1.7x`, and `2.0x` playback speeds and automatically adds **Notes Reading Time** (`0%`, `+25%`, `+50%`, `+75%` of raw lecture duration).
  - **QBank / MCQs:** Estimates **solving time** (without bloated auto-review), and prompts optionally to **log your MCQ score & percentage** upon completion.
  - **Meal & Sleep Guidance:** Weaves in meal/stretch breaks and offers **encouraging, non-forceful** tips toward an early-wake ~8h sleep routine, plus a 1-click **🔄 Rebalance Now** button if waking up late.
- **Shareable Study Reports (`/profile`)**
  - Shows Today/Week/Total focused hours, daily goal bar, today's To-Do checklist, and MCQ accuracy — with a 1-click **📤 Share Report in Chat** button (and a **🔒 Private Mode** toggle).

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

---

## Running Automated Tests
```powershell
.venv\Scripts\pytest.exe
```
