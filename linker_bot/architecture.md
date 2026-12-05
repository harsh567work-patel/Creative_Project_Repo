# Discord Workspace Bot: Vertical Slice Architecture

Dec 4, 2026 · @harsh

## The approach

Build one codebase in which every feature is a thin slice from Discord command to database and Google, finished and tested before the next begins. This is a proposed design, based on a Python stack and PostgreSQL.

Four rules keep it efficient. Each slice owns its commands, logic, jobs and tables. One slice calls another only through its `api.py` file.

Code moves into the shared core only when a second slice needs it. Each slice asks for its Google permission only when a member first uses that feature.

## System picture

&#91;embedded content: system architecture · 3 processes, 9 slices, shared core\]

All three processes run from the same codebase, and the worker also sends reminders back to Discord. The AI model, added in slice 7, is called only by the Assistant.

## Shared core

Keep the core small: settings, database sessions, the job queue, logging and three safety wrappers.

The token vault encrypts Google tokens with [MultiFernet](https://github.com/pyca/cryptography/blob/39.0.1/docs/fernet.rst). The Google client wrapper retries temporary errors, marks a connection broken on `invalid_grant`, and gives each thread [its own transport](https://chromium.googlesource.com/external/github.com/google/google-api-python-client/+/0450f7e9d79ae17289bf86c9684abf1ae439fc38/docs/thread_safety.md).

The Discord wrapper acknowledges commands [within 3 seconds](https://docs.discord.com/developers/interactions/receiving-and-responding) and keeps personal replies private. The core also holds the member record, including time zone.

## Slices in build order

Build in this order, and start a slice only when the previous one passes its done test.

### 0. Skeleton: `/status`

Run the bot, web app, worker and database together, with the first migration. **Done when** `/status` confirms the database and worker are alive, including after a restart.

### 1. Account: `/link`, `/unlink`

Owns `connections` and `oauth_states`. Links are single-use, expire quickly and show which Discord account is connecting. **Done when** revoked access produces one relink notice and `/unlink` erases the member's data. As later slices add tables, each registers its own cleanup.

### 2. Today: `/today`, `/timezone`

Reads Calendar events and stores nothing from them. **Done when** all-day, recurring and cancelled events display correctly in the member's time zone.

### 3. Tasks: `/tasks`, `/addtask`, `/done`

Reads and writes Google Tasks, which [stores a due date but no time](https://developers.google.com/tasks/reference/rest/v1/tasks) through the API. **Done when** a task added in Discord appears in Google and can be completed from either side.

### 4. Reminders: `/reminders`

Owns `reminder_settings` and `sent_reminders`, using periodic checks first. Includes quiet hours and an optional daily digest. **Done when** a restart causes no lost or duplicate reminder in your tests, and blocked messages are recorded.

### 5. Live sync

Adds Calendar push notifications, owning `sync_state` and `watch_channels`. Periodic checks remain as backup. **Done when** channels renew and a [410 response triggers a full sync](https://developers.google.com/calendar/api/guides/sync).

### 6. Notes: `/note`

Saves to a Google Doc using the narrow [`drive.file` permission](https://developers.google.com/docs/api/auth), replacing Keep. Owns `note_documents`. **Done when** a deleted notes document is recreated cleanly.

### 7. Assistant: `/ask`

Turns plain language into actions through the Tasks and Notes `api.py` files. It validates output and waits for Confirm before changing anything. **Done when** unclear dates prompt a question and normal commands work with AI switched off.

### 8. Stats: `/stats`

Owns `daily_totals`: completed tasks, overdue tasks and meeting minutes. History starts when this slice ships unless you backfill it. **Done when** deleting an old event leaves past totals unchanged and missing syncs are labelled.

## Folder layout

Organise by feature, so most changes stay inside one folder.

```text
app/
  core/            config, db, queue, vault, google, discord_ui, members
  slices/
    status/
    account/
    today/
    tasks/
    reminders/
    live_sync/
    notes/
    assistant/
    stats/
  entrypoints/     bot.py, web.py, worker.py
migrations/
tests/             shared fakes for Google and Discord
```

Inside a slice, use only the files it needs: `commands.py`, `service.py`, `models.py`, `jobs.py`, `routes.py`, `api.py` and `test_service.py`. Commands stay thin, while `service.py` holds the rules and can be tested without Discord.

Use Python 3.11 or newer and PostgreSQL 15 or newer, which suits [Procrastinate](https://github.com/procrastinate-org/procrastinate) for background jobs.

## Release checkpoints

Slices 0 to 2 make the first demo, and slices 3 and 4 make it useful every day. Add error tracking before inviting real users. Slices 5 to 8 can follow based on what members actually use.

Postpone a web dashboard, server leaderboards and Keep support. Before going beyond a small test group, plan for Google's [unverified-app user cap and verification](https://support.google.com/cloud/answer/15549945?hl=en).
