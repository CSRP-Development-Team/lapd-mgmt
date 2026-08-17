# LAPD Management

LAPD Management is a Discord bot for the Los Angeles Police Department, a department within California State Roleplay. It handles moderation, staff management, deployments, and general utility/fun commands.

## What This Repo Contains

- A Discord bot (`discord.py`) with hybrid prefix and slash commands
- Persistent local storage for settings and modlogs
- Owner/dev tooling: a Jishaku-based Discord console and a Claude prompt runner

## High-Level Architecture

The main entry point is [`bot.py`](./bot.py), which imports and runs the bot from [`bot_app.py`](./bot_app.py). `bot_app.py` sets up the bot, loads cogs, initializes Sentry, and runs a stdin console listener alongside the bot for operator tooling.

## Core Features

- **Moderation**: warn, kick, ban, unban, mute, unmute, infract, modlog lookup and clearing, legacy modlog sync
- **Infraction appeals**: an Appeal button on every infraction DM, reviewed with Accept/Reject buttons in the appeals channel
- **Staff management**: retire, reinstate, demote, promote, IA-specific infractions and promotions
- **Quotas**: named weekly ticket quotas per rank, resetting Friday 23:59 GMT, each with its own enforcement notice and channel, all built from an interactive panel
- **Officer inactivity**: Internal Affairs is pinged when an officer goes two weeks without speaking
- **Applications**: application forms with custom questions, DM-based interviews, apply panels, accept/deny review with automatic role changes, and CSV export
- **Tickets**: ticket panels and multi-panels, optional pop-up forms, claiming, close requests, browser-hosted Discord-style transcripts, per-ticket IDs and lookup, per-ticket member/role add and remove, and a 48-hour inactivity auto-close with a per-ticket opt-out
- **Deployments**: deployment announcement embeds
- **Training**: training requests with Accept/Reject buttons, mandatory rejection reasons, rejection DMs, and a full request/decision log
- **Arrests**: `-arrest` charge sheets with case numbers, logged to the arrest log channel
- **Giveaways**: `-giveaway <prize> <duration>` with an Enter Giveaway button, automatic rolling, and reroll
- **Economy**: balances, `-payout`, `-tax`, `-buy`, a sectioned shop managed from `/shop manage`, and daily/weekly/monthly role income
- **Roles**: `-role @user <role>`, capped at the caller's own highest role
- **Feedback, reports and suggestions**: `-feedback`, `-report`, `-suggest` with `-approved`/`-reject`
- **Embeds**: `/embed` builds and posts an embed from a hex colour, title, and content
- **Utility**: help, ping, uptime, say (plus dev-only `claude`)
- **Fun/media**: reminders, trivia, avatar, TTS, dog/cat images
- **Owner/dev tooling**: a Discord-based console and bot restart via Jishaku, plus a Claude prompt runner

## Tech Stack

- Python 3
- `discord.py`
- `aiohttp` (also serves ticket transcripts), `requests`, `python-dotenv`, `sentry-sdk`, `boto3`

## Repository Layout

```text
.
|-- bot.py                     # Main entry point
|-- bot_app.py                 # Discord bot setup, cog loading, console tooling
|-- config.py                  # Environment loading and permission constants
|-- cogs/                      # Discord bot features, grouped by domain
|-- lib/                       # Transcript web server, audio, and Claude runner support
|-- requirements.txt           # Python dependencies
`-- update.sh                  # Pull/restart helper for PM2-based deploys
```

## Important Runtime Files

The repo uses several local files for state and operational data. Most are ignored by Git and created at runtime.

- `afk.json`
- `applications.json` and `application_submissions.json`
- `arrests.json`, `economy.json`, `giveaways.json`, `training_requests.json`
- `training_results.json` — every training and certification result issued, so quotas can count them
- `guild_settings.json`
- `modlogs.json` and `modlogs.sqlite3`
- `retirements.json`
- `tickets.json` and `ticket_data.json`
- `feedback.json`, `reports.json`, `suggestions.json`
- `infractions.json` — infractions and their appeals, so appeal buttons survive a restart
- `quota.json` — the named quotas: their roles and requirements, enforcement channel and notice wording
- `activity.json` — when each member last sent a message, for the inactivity watch
- `documents.json` — the document register: each document and the name, email and Discord ID of everybody with access
- `transcripts/` — rendered ticket transcripts served by the transcript server, plus the message archive each **View Transcript** replays
- `ship_stats.json`
- `log.txt`

## Prerequisites

Before running the project, make sure you have:

- Python 3.11+ recommended
- `ffmpeg` on the host `PATH` (required by the music cog for voice playback)
- A Discord bot application with the required intents enabled
- Access to any external services your deployment expects (e.g. PRC/ERLC API credentials, Sentry credentials)

## Installation

### 1. Clone the repository

```bash
git clone <your-repo-url>
cd "LAPD Management"
```

### 2. Install Python dependencies

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 3. Create your environment file

Create a `.env` file in the repo root and fill in the required values (see Environment Variables below).

## Environment Variables

- `BOT_TOKEN`: Discord bot token
- `SERVER_KEY`: PRC/ERLC server key
- `IS_TESTING`: Optional testing-mode switch
- `SENTRY_DSN`, `SENTRY_API_TOKEN`, `SENTRY_API_KEY`
- `LOG_SERVER_AUTH`, `ERM_API_AUTH`
- `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `S3_BUCKET_NAME`, `AWS_REGION` (S3 image upload; also hosts ticket transcripts when set)
- `TRANSCRIPT_BASE_URL`: public URL of the built-in transcript server, e.g. `https://transcripts.example.com`. **Set this** or transcript links point at `localhost`.
- `TRANSCRIPT_PORT` (default `8080`) and `TRANSCRIPT_HOST` (default `0.0.0.0`): where that server binds
- `YTDLP_COOKIE_FILE`, `YTDLP_PROXY`: Optional music-cog overrides (see Music below)

## Running the Project

```bash
python3 bot.py
```

This connects the Discord bot and starts the stdin console listener.

## Discord Command Model

The bot uses:

- prefix commands with `-`
- hybrid commands that also register as slash commands

Discord caps an app at **100 global slash commands**. Most day-to-day commands — the fun, music and TTS families, `-apply`, `-feedback`, `-report`, `-suggest`, `-role`, `-ticket lookup` and others — are deliberately prefix-only to keep that budget clear. A command being missing from the slash list does not mean it is gone; try it with `-`.

## Cog Overview

The following cogs are loaded by default from [`bot_app.py`](./bot_app.py):

- `cogs.moderation`
- `cogs.quarantine`
- `cogs.fun`
- `cogs.music`
- `cogs.tts`
- `cogs.utility`
- `cogs.events`
- `cogs.serverlogs`
- `cogs.settings`
- `cogs.staffmgmt`
- `cogs.applications`
- `cogs.tickets`
- `cogs.deploy`
- `cogs.training`
- `cogs.embeds`
- `cogs.arrests`
- `cogs.giveaways`
- `cogs.economy`
- `cogs.roles`
- `cogs.feedback`
- `cogs.reports`
- `cogs.suggestions`
- `cogs.quota`
- `cogs.documents`
- `cogs.activity`
- `cogs.commandlist`
- `cogs.on_command_error`

### Notable command groups

- `moderation`: ban, clear_all_modlogs, clear_modlogs, infract, kick, lookup, moderationsync, modlogs, mute, overrule, unban, unmute, warn
- `staff management`: demote, reinstate, retire, infract2, promote, promote2
- `utility`: help, help_command, ping, say, uptime (plus dev-only `claude`)
- `fun`: 1v1trivia, 8ball, afk, avatar, cat, coinflip, dog, remindme, ship, trivia, vctts
- `music`: play, skip, pause, resume, stop, queue, nowplaying, loop, shuffle, removesong, clear, volume, join, leave, plus `ari`/`endari`
- `applications`: apply, applications, export_applications
- `tickets`: tickets, ticketlist, ticketblacklist, `-ticket lookup <id>`, open, close, closerequest, inactive, add, remove, rename, claim, unclaim, transfer, transcript, `-autoclose exclude`
- `quota`: `-IA quota`, `-IA quota enforcement`, `-FTO quota`, `-quota`, `-quota <name>`, `-quota enforce <name>`, `-quota exclude`, `-quota manage` (interactive panel; custom commands and their wording are set here)
- `activity`: `-inactivity list`, `-inactivity check @user`, plus the automatic two-week officer inactivity alert
- `deploy`: `-deploy` and `-enddeploy` announcement embeds, `-deployment request`
- `training`: `-training request` pings the Field Training Officer role, then trainers answer with the Accept/Reject buttons; `-training results` and `-certification result` post score sheets
- `command list`: `-commands`, `-commands post [#channel]`
- `embeds`: `/embed` (also `-embed`) builds an embed from `title`, `description`, `colour`, `fields`, and image options
- `arrests`: `-arrest <username> <charges>` and `-arrests <username>`
- `giveaways`: `/giveaway` and `-giveaway <prize> <duration>`, plus `-gend` and `-greroll`
- `economy`: `-balance`, `-balance lb`, `-leaderboard`, `-payout`, `-tax`, `-reset money`, `-payraise`, `-work`, `-crime`, `-scavenge`, `-rob`, `-buy`, `-restock`, `-removestock`, `-payment manage`, `-shop manage`, `-shop ...`, `-income ...`
- `documents`: `-document log [name]`, `-document manage`, `-document post [#channel]`
- `roles`: `-role @user <role>`, `-roleinfo <role>`
- `feedback`: `-feedback @officer <1-10> <reason>`, `-feedbacks [officer]`
- `reports`: `-report @user <reason>`, `-reportlookup RP-12`
- `suggestions`: `-suggest <idea>`, `-approved <id> [response]`, `-reject <id> [response]`, `-suggestinfo <id>`
- `quarantine`: quarantine, unquarantine (`-unq`), quarantined, quarantinesetup, plus the automatic mass-mention and raid trip wires
- `tts`: tts, speak, ttsskip, ttsclear, ttsengine, ttslang, ttsvoice, ttsvoices, ttsspeed, ttspitch, ttsvolume, ttsignore, ttsunignore, ttssettings, ttshelp

Run `/setup` or `/settings` in-server to configure channels, roles, ranks, and permission checks for all of the above.

## Music

[`cogs/music.py`](./cogs/music.py) streams YouTube audio through `yt-dlp` + `ffmpeg`, one queue per guild.

- Standard controls: `-play <song or link>` (playlists supported), `-skip`, `-pause`, `-resume`, `-stop`, `-queue`, `-nowplaying`, `-loop [off|track|queue]`, `-shuffle`, `-removesong <position>`, `-clear`, `-volume <1-200>`, `-join`, `-leave`.
- The player disconnects after 5 minutes with an empty queue.
- `-ari` plays Ariana Grande (Side To Side, Be Alright, and the rest of the hits) shuffled on endless repeat, refilling the queue forever and rejoining voice if disconnected. While it is running, only <@1023342592001310751> can stop, pause, clear, or change the volume, and only they can end it with `-endari`. Edit `ARI_END_USER_IDS` in `cogs/music.py` to change who holds that control.
- Ari mode resolves every song with `official_only`: a candidate is only played when the uploader is the artist themselves (their channel, their Vevo, or a `- Topic` channel) and the title carries no remix, cover, sped-up, live or instrumental marker. Anything else is skipped rather than played. Those uploads live on YouTube, so `-ari` needs working YouTube extraction — see the cookies note below. SoundCloud carries almost nothing official for this catalogue.

YouTube blocks extraction from many datacenter IPs. If playback fails with `Sign in to confirm you're not a bot`, export a Netscape-format `cookies.txt` from a signed-in browser and point `YTDLP_COOKIE_FILE` at it (a `cookies.txt` in the repo root is picked up automatically), or route requests through `YTDLP_PROXY`.

## Applications

The applications system mirrors the Appy bot's workflow.

- **`/applications`** opens the management dashboard: create application forms, edit their questions, and configure channels, roles, messages, and advanced options. It also manages **panels**.
- **Questions** can be short text, paragraph, or multiple choice, and each may be required or optional. They are reordered from the questions menu.
- **Panels** are messages posted to a channel that list your open applications as either buttons or a dropdown, so members can apply without a command.
- **`/apply [application]`** starts an application. Members answer the questions one at a time in their DMs and can reply `cancel` at any point.
- **Submissions** are posted to the form's review channel with **Accept** and **Deny** buttons. Reviewers are prompted for an optional reason, which is included in the applicant's DM. Accepting or denying applies the configured role changes automatically.
- **Per-form settings** include required and restricted roles, application manager roles, submission ping roles, roles added/removed on accept and deny, the submitted/accepted/denied DM messages, a reapplication cooldown, a pending-application limit, and what happens when an applicant leaves the server.

Panel and review buttons are persistent, so they keep working after the bot restarts.

## Tickets

The ticket system mirrors the Tickets (ticketsV2) bot's workflow, plus the ability to remove people from a ticket.

- **`/tickets`** opens the management dashboard: create ticket panels, configure them, group them into **multi-panels**, and edit server-wide ticket settings (default category, transcript and log channels, support roles, ticket administrators, blacklist, naming scheme, open-ticket limits, close confirmation, claim restrictions, inactivity auto-close).
- **Panels** are messages with a button that opens a ticket. Each panel has its own embed, button, ticket category, support roles, ping roles, welcome message, naming scheme, ticket limit, and transcript channel. A panel may also define a **form** of up to five questions, asked in a pop-up modal before the ticket is created; the answers are posted in the ticket.
- **Multi-panels** combine several panels into one message, as buttons or a dropdown.
- **Ticket channels** are created with the opener and the support team allowed, and open with a pinned control message offering **Close**, **Close With Reason**, and **Claim**.

### Ticket commands

- `/open [panel] [subject]` — open a ticket without a panel message
- `/close [reason]` — close the ticket, archive the transcript, and delete the channel
- `/closerequest [delay] [reason]` — ask the opener to confirm; auto-closes when the delay elapses (default 12h)
- `/add <member or role>` — grant access to the ticket
- `/remove <member or role>` — revoke access to the ticket, including support staff whose role would otherwise grant it (the ticket opener cannot be removed)
- `/claim`, `/unclaim`, `/transfer <member>` — claim handling
- `/transcript` — save a transcript without closing the ticket
- `/ticketlist [user] [status]` — list open or closed tickets
- `-ticket lookup <id>` — everything on file for one ticket (see below)
- `-rename <name>`, `-inactive [reason]`, `-ticketblacklist <member or role>` — prefix only
- `-autoclose exclude` — stop this ticket ever being auto-closed; `-autoclose include` puts it back, `-autoclose` on its own reports where it stands

### Inactivity auto-close

A ticket nobody has spoken in for **48 hours** closes itself with the reason *Autoclosed due to inactivity*. The wait can be changed per server under `/tickets` → Settings → inactivity auto-close; leaving it unset uses the 48 hours.

`-autoclose exclude`, run inside a ticket, exempts that one ticket from the clock permanently — it will not close no matter how long it sits. `-autoclose include` puts it back on the clock and restarts the count from that moment, so a ticket that was excluded for a month does not close the instant it is re-included.

### Ticket IDs and lookup

Every ticket has a sequential ID, shown in the channel topic, on the panel embed, and on the close log.

`-ticket lookup 42` returns whether it is open or closed, its channel, who opened it, when, the panel, how long it was open, who claimed it, who closed it and why, who was added, the form answers, and — once closed — a **View Transcript** button. Support team only.

### Transcripts

A closed ticket is archived twice over: as a rendered HTML page for a browser, and as a **replayable message archive**.

**View Transcript** uses the archive. Pressing it rebuilds the ticket as a channel named `transcript-<id>` under the **Transcripts** category and replays its messages back through a webhook, so it reads exactly as it did when the ticket was open — right names, right avatars, right order — instead of an HTML file you have to download first.

- The channel is **read-only**: it is invisible to everybody except whoever opened it, and they cannot send messages, react, or start threads in it.
- **Nothing said in it is ever saved.** Pressing **Close Transcript** deletes the channel and that is the end of it — no transcript is built from a transcript, so anything anybody manages to post there is gone with the channel.
- Pressing **View Transcript** again while it is still open lets you back into the same channel rather than building a second copy.
- The most recent **200** messages are replayed; anything before that is only in the browser copy, and the channel says so.
- The support team and the ticket opener can open a transcript. Nobody else can.

The rendered HTML page is still there behind **Open In Browser**, and reads like Discord itself: avatars, usernames, bot tags, message grouping, replies, embeds, attachments, and inline images. It is **hosted**, not just attached, so the link opens in a browser rather than downloading a file:

1. S3 is used when `S3_BUCKET_NAME`, `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` are set.
2. Otherwise [`lib/transcript_host.py`](./lib/transcript_host.py) writes the transcript to `transcripts/` and serves it from an aiohttp server started with the bot.

> **Set `TRANSCRIPT_BASE_URL`** to whatever the outside world reaches that server on, for example `https://transcripts.example.com`. Without it the link falls back to `localhost` and only opens on the host itself. `TRANSCRIPT_PORT` (default `8080`) and `TRANSCRIPT_HOST` (default `0.0.0.0`) control where it binds.

A transcript is built on every close whether or not a transcript channel is configured, so `-ticket lookup` can hand it back later. **View Transcript** appears on the transcript channel post, the ticket log embed and `-ticket lookup`; the DM to the opener gets the browser link and the HTML file instead, since a DM has no guild to reopen the channel in. Panel and ticket buttons are persistent, so they keep working after the bot restarts.

## Permissions and Access Control

Permissions are controlled through Discord role IDs and user IDs, configurable per-guild via `/settings` (stored in `guild_settings.json`). Some baseline IDs also live in [`config.py`](./config.py).

## Jishaku and Console Tooling

On startup, the bot attempts to load `jishaku`. If available, it registers extra subcommands including:

- `jsk restart`
- `jsk console`

The custom console view allows an authorized operator to run shell commands from Discord in an interactive PTY session. Treat this as highly privileged functionality.

## Server Logs

[`cogs/serverlogs.py`](./cogs/serverlogs.py) writes an audit trail of everything that happens in the server: messages edited and deleted (including bulk purges and uncached messages), reactions added, removed and cleared, members joining and leaving, nickname/role/timeout changes, profile changes, bans and unbans, voice joins/leaves/moves and mute/deafen/stream state, channels, roles, emojis, stickers, threads, invites, webhooks, scheduled events, and server settings.

- Set the destination with `-settings` → Channels → **Server Log Channel**. Nothing is logged until it is set.
- **Member Log Channel** is optional: when set, member events go there instead of the server log.
- Where Discord records it, the audit log is consulted for who performed an action (deletions, kicks, bans, role/channel edits). That needs **View Audit Log**.
- Embeds are batched ten to a message every two seconds, so a raid cannot rate-limit the bot out of logging it.
- Anyone leaving while holding **Los Angeles Police Department**, **Department Overseer** or **CSRP High Rank** also pings Internal Affairs in <#1244251745362907217>, with the member and every role they held before leaving. The channel is `DEPARTURE_ALERT_CHANNEL_ID` in that cog; the watched roles are matched by name.

## Quarantine

[`cogs/quarantine.py`](./cogs/quarantine.py) strips a member of every role and isolates them in a single channel.

- Quarantined members can only see <#1140915873289355290>; every quarantine and release is logged in <#1538636949445935175>, so nothing about a quarantine is posted where the quarantined member can read it.
- `-quarantine @user <reason>` isolates somebody; `-unquarantine @user` and `-unq @user` both hand every role back.
- Everybody quarantined is DMed the reason, who did it, and where to appeal. A closed DM is not treated as a failure.
- **Mass-mention wires.** Any of these quarantines the sender automatically. The pings do not have to be at the same person:
  - **6+ pings within 7 minutes**
  - **8+ pings within 45 minutes**
  - pinging **@everyone** or **@here**
  - pinging the **FTO role** anywhere other than <#1171708947485446144>
  - pinging **any role that reaches more than 10 people** — one message is enough, no burst required. Bots do not count towards the total, and the FTO role is allowed in its own channel.
- Nothing said in <#1208526355613093980> counts towards the mass-mention wires: pass pings, quota enforcement and promotions are meant to name a lot of people at once.
- Department Overseers and <@&1498651691699015833> are the only ones exempt from the mass-mention wires. They are still caught by everything below.
- **Raid wires.** Caught no matter who does it — only Jensyy is spared. Within one hour, any of: **3+ roles/channels deleted**, **3+ roles/channels edited** (renames, permission changes), **6+ roles/channels created**, or **3+ members banned/kicked**. Roles and channels are pooled, so alternating between them still trips the wire. This needs **View Audit Log**.
- Department Overseers can only be quarantined by hand by a bot administrator — the Office of The Chief cannot. Releasing them is not restricted.

## Quotas

[`cogs/quota.py`](./cogs/quota.py) holds each rank to a number of tickets claimed **and/or training results issued** per week.

**The quota week runs Friday 23:59 GMT to Friday 23:59 GMT.** Nothing is zeroed on a timer: every claim is already stored with its timestamp, and the week's figure is the count of claims after the most recent Friday cut-off. A restart, an outage, or a late-running task over the boundary therefore cannot lose or double a week.

A quota is a **named set**: its own roles and requirements, its own enforcement channel, its own notice wording, its own extra manager roles, and its own commands. Internal Affairs and the LAPD are created for you on first use — Internal Affairs ships configured, the LAPD starts empty — and any number of others can be added from the panel.

Each role can be held to two things at once:

| Requirement | Where the number comes from |
| --- | --- |
| **Tickets** | Ticket claims, counted from the timestamps in `ticket_data.json` |
| **Training results** | Score sheets the member has issued with `-training results` and `-certification result` |

Set either to `0` to leave it out; a role with both has to meet both to pass the week.

| Rank | Tickets per week |
| --- | --- |
| <@&1467390460275458185> | 3 |
| <@&1467390458669039858> | 2 |
| <@&1467390455472848977> | 1 |
| <@&1467390452247560361> | 1 |
| <@&1467390447516385362> | 0 |

- `-IA quota` — this week's standings: who met quota, who is short, and when the week resets. Any member a quota applies to can read it.
- `-IA quota enforcement` — posts the **IAD Quota Enforcement** notice to <#1208526355613093980> and nowhere else. It is a plain message, not an embed, exactly like `-say`: the header, the divider rows, the list of everybody who fell short with their count against their quota, the demotion notice, and the signature. A list too long for one message is split across several, keeping the header on the first and the signature on the last.
- `-quota` — every quota on the server and the numbers behind it.
- `-quota <name>` — one quota's standings. Every quota answers to its own name, so a quota created as *Air Support* is read with `-quota air-support`; anybody it applies to can read it.
- `-quota enforce <name>` — post that quota's enforcement notice to its own channel.
- `-quota manage` — **the panel.** Pick a quota from the dropdown, or create one, then configure it:
  - **General** — rename it, change its description, or delete it. Renaming does not change the name it is read by, so `-quota <name>` keeps working.
  - **Roles** — pick any number of roles at once and give them a weekly requirement — tickets, training results, or both — then edit or remove each one from its own page, which also shows how many members hold it.
  - **Commands** — the commands this quota answers to. `-IA quota` is not written into the code: it is a custom command on the Internal Affairs quota, so it can be renamed, removed, or joined by others. Add up to three words (`IA quota`, `IAD activity`), and the enforcement notice always sits underneath as a subcommand whose name — `enforcement` by default — is editable here too. A command already used elsewhere in the bot is refused rather than silently shadowing it.
  - **Enforcement** — choose the channel, rewrite the header, the notice and the signature, **Preview** the whole thing where only you can see it, or **Post Now**.
  - **Access** — roles allowed to manage and enforce *this* quota, on top of the server-wide permission.
  - **Standings** — this week's claims against the quota, with a refresh.
  - `-quota manage <name>` opens straight onto that quota.

A member holding two quota roles is held to the higher of the two, per requirement. Enforcement and `-quota manage` are open to bot administrators, anyone with **Manage Server**, whoever is set under `-settings` → Permissions → **IA Infractions**, anyone added under Permissions → **Quotas**, and — for a single quota — the roles listed on its Access page.

> Custom commands are stored per quota but registered globally, so if two servers ever gave two different quotas the same wording, the first one loaded keeps it and the second is skipped with a warning in the log.

## Officer Inactivity

[`cogs/activity.py`](./cogs/activity.py) watches how long officers go without speaking.

- Every message refreshes the sender's clock; writes are batched to disk every five minutes rather than on every message.
- Every six hours, anybody holding the **Los Angeles Police Department** role who has not sent a message in **two weeks** is reported to Internal Affairs in <#1244251745362907217>, with the IA role pinged — the same channel used when somebody with a command role leaves.
- An officer who stays quiet is reported again once a week, not on every sweep.
- Somebody the bot has never seen speak gets their clock started the first time they are scanned instead of being reported straight away, so switching this on does not fire a fortnight of alerts at once.
- `-inactivity list` shows who is currently overdue and `-inactivity check @user` shows when one officer last spoke, without touching the re-alert schedule.

## Infractions and Appeals

`-infract` (LAPD) and `-infract2` (Internal Affairs) both file the infraction in `infractions.json` under a six-digit **Infraction ID**, which appears on the public embed, in the DM, and on every message the appeal produces.

1. The DM carries a red **Appeal** button. Only the infracted member can press it, and only once.
2. It opens a modal asking for the reason the infraction should be revoked and the evidence behind it. Both are required. The appeal is only recorded once it has actually reached a reviewer, so a delivery failure leaves the member free to try again.
3. The appeal is posted to <#1538406658022318090> with the issuing officer pinged, under **Accept Appeal** and **Reject Appeal** buttons. The issuing officer decides it; bot administrators and anyone with **Manage Server** can step in.
4. **Accept Appeal** announces the revocation in <#1208526355613093980>, pinging the member and quoting the infraction ID, as a reply to the original infraction message where the two are in the same channel. IA infractions are logged elsewhere, so those get a jump link in the announcement and a reply left on the original message instead — Discord does not allow a reply to cross channels.
5. **Reject Appeal** asks for a reason and DMs the member *"Your appeal has been denied for: …"*.

Either way the appeal message is edited to record the outcome: its decision buttons are retired, its title becomes **Infraction Appeal Accepted** or **Infraction Appeal Denied**, and it turns **green** for an accepted appeal or **red** for a denied one. The decision DM carries the same colour, and `-lookup <id>` reads the whole case back — the infraction, the appeal, the decision and who made it — in the colour of its outcome.

The ID sits on the far end of the infraction embed's footer — `Signed By: … • Infraction ID: 123456` — so it reads as a reference rather than as part of the signature.

**`-overrule <infraction id> <accepted|denied> <reason>`** replaces a decision, or makes one where none has been made — an infraction does not have to have been appealed to be overruled. The record, the message in the appeals channel and the member's DM all move to the new outcome, and the previous decision, if there was one, is kept on the record and shown on both.

An overruled **accepted** appeal announces the revocation in <#1208526355613093980> exactly the way **Accept Appeal** does — the member is pinged and the infraction ID quoted — with one extra line naming who did it:

```
@officer 's infraction has successfully been appealed
**Infraction ID:** `123456`
-# Overruling issued by notjensyy
```

The overruling officer is named by **username, not a ping**. `-overrule` is limited to **Commander** and the **Office of The Chief** (matched by role name, with the Commander rank role from `-settings` → Roles & Ranks honoured as well).

Every message an infraction produces carries a **Copy ID: 123456** button: the public embed, the DM, the appeal, the decision DMs and `-lookup`. Discord will not copy text straight out of an embed, so the button hands the ID back in a code block, which every client does give a copy control for. The buttons survive restarts.

## Training Requests, Results and Certifications

[`cogs/training.py`](./cogs/training.py) posts a request for a Field Training Officer, lets trainers answer it, and posts the scores afterwards.

**`-training request`**

- The embed is yellow while pending, green once accepted, and red once rejected.
- Rejecting opens a modal that requires a reason; the reason is DMed to whoever asked for training.
- Every request, acceptance and rejection is logged in <#1537944209250590790>, and so is every training result and certification result posted — officer, instructor, score, verdict and a jump link to the sheet.
- Only Field Training Officers (or an administrator) can press the buttons, and each request can only be answered once.

**`-training results` / `/training results`** — posted as a plain message, not an embed, and only in <#1217926853621186640>.

| Category | Out of |
| --- | --- |
| Traffic Stop | 25 |
| Code 5 Stop | 35 |
| Legal and RTO Assessment | 30 |
| Professionalism and Tactical Mindset | 20 |
| **Total** | **110** |

```
-training results @officer 20 30 25 18 failed
```

The four scores are added up for you and the sheet ends on **Result:** `Passed.` or `Failed.` — a choice on the slash command, and either word on the prefix one. A score above its maximum is refused rather than clamped, so a typo cannot quietly pass somebody.

**`-certification result` / `/certification result`** — the certification sheet, posted where it is run and DMed to the officer, who is pinged on the post.

```
-certification result @officer "Motorcycle Certification" 9 8 7 120 passed
```

The certification name is whatever the instructor types, and the scores are capped at 10, 10, 10 and 180 seconds. **Overall Score** is the three section scores added up, out of 30, so it can never disagree with the sheet above it.

Both commands file the sheet against the officer who issued it, which is what a quota's **training results** requirement counts. `-training scores [@member]` reads that count back for the current quota week.

## Economy and Shop

[`cogs/economy.py`](./cogs/economy.py) is a UnbelievaBoat-style currency with a shop attached.

- `-payout @user 500` and `-tax @user 500` are limited to bot administrators, the Office of The Chief, and anything set under `-settings` → Permissions → Economy.
- `-reset money` sets **every** balance on the server to zero, behind a Yes/No confirmation. Purchases, shop stock and pay rates are left alone. Same permission as `-payout`.
- `-payraise @user 12.5` gives **that one member** a personal raise, anywhere from `0.01%` to `99.99%`. It is theirs alone — nobody else's pay moves — and it is added on top of what they earn from `-work`, their role income, a successful `-crime` and a successful `-rob`. `-payraises` lists everybody on one and `-removeraise @user` takes it away.
- `-balance [@user]` shows a balance and where it places on the server. `-balance lb` (also `-leaderboard`) ranks **everybody** with money, richest first, ten to a page with the total in circulation underneath.
- `-buy <item name or ID>` is open to everyone; every item carries a short ID as well as a name, and either one buys it. Items can carry a role that is handed out on purchase, and optional stock.
- `-shop` posts the shop panel: a dropdown of sections, each showing its items — with their IDs, stock and whether they have sold out — in a reply only the person who clicked can see, under a **Buy** dropdown that spends their balance straight away. Price and stock are re-read at the moment of purchase, so a panel left open for a week cannot sell at an old price or past the last unit.
- **`-shop manage`** is the whole management surface in one panel: create and delete sections, create and delete items, set a price, set how many can be purchased, put an item on or off sale, choose the role an item grants, and post the public shop panel either in the current channel or into any channel you pick from the dropdown. Every change — and every purchase — is logged in <#1538623599898927124>.
  - An item taken off sale stays in the panel but disappears from the public shop and cannot be bought.
  - "Amount that can be purchased" is total stock — set it to `unlimited` for no cap. It counts down as people buy, and the item shows as **Sold out** at zero.
- **`-restock 10 Custom Role`** puts more of an item back on the shelf and **`-removestock 5 Custom Role`** takes some back off; both take an item name or its short ID and report the stock before and after. An item on `unlimited` has no stock to move, so it is refused rather than silently capped. (`-remove` already belongs to the ticket system, which is why this is `-removestock` rather than `-remove stock`.)
- The same jobs are still available one at a time as `-shop addsection`, `-shop additem`, `-shop removeitem`, `-shop setprice` and `-shop removesection`.
- **Only <@&1246283518158438430> (and bot administrators) can change the shop** — that covers the panel and every `-shop` subcommand. Handing out money stays a separate permission.
- `-work` pays a member for a shift. `-payment manage` sets what each role earns and how long it has to wait before the next shift (`30m`, `2h`, `1d`, or a bare number of hours); somebody holding two paid roles works the better paying of the two, and `-payment` lists the rates. Setting the rates needs the same permission as `-payout`.
- `-income set @role 500 daily|weekly|monthly` puts a role on the payroll; a background loop pays every member holding it once per period.

### Making money the hard way

- **`-crime`** is a straight coin flip on a 30 minute cooldown: half the time the job pays between $250 and $2,500, half the time it goes wrong and costs a share of what you are carrying. **`-scavenge`** is the same flip on a 10 minute cooldown for smaller, safer jobs. A fine is always a percentage of the balance rather than a flat number, so a new officer cannot be wiped out by one bad roll.
- **`-rob @user`** is the same coin flip against somebody else, on an hour's cooldown. Win and you take 5–20% of theirs; lose and you drop 5–20% of your own — and **they pick it up**, so being robbed at is not purely a downside. You need $250 of your own to risk it and they need $500 worth taking.
- **<@1023342592001310751> cannot be robbed**, and his balance is topped up to **$1,000,003,729,395** the first time the economy sees him, so he stays the richest officer in the department. `-reset money` puts him straight back there.

## Command List

[`cogs/commandlist.py`](./cogs/commandlist.py) answers "what can this bot do, and who can do it" from the command tree itself, so a command added tomorrow — or a quota command renamed from the panel — appears without anything being edited.

- `-commands` — every prefix command in the bot with a one-line description, grouped by category and paged.
- `-commands post [#channel]` — the same list with **who can run each command** on every line, posted as plain messages. It defaults to <#1277122412885971095>. Server managers only.

Access is read back off each command's checks: the permission decorators in `config.py` all close over the permission key they look up, so the key is pulled out of the closure and named after `-settings` → Permissions. Commands that check permission in their body instead — the shop, quotas, `-overrule`, `-deployment request` — have their answer written down in `ACCESS_OVERRIDES` at the top of the cog, which is the one place to edit if a rule changes.

## Deployments

[`cogs/deploy.py`](./cogs/deploy.py) announces deployments and takes requests for them.

- `-deploy` and `-enddeploy` post the announcement embeds to the configured deployment channel.
- `-deployment request` pings <@&1262537101920964648> and <@&1388868506983862406> to say who has asked for a deployment. Only <@&1533914640785080370>, <@&1533914681847316722> and <@&1246283518158438430> may ask, and **only in <#1533917011338465440>** — asking anywhere else is refused rather than pinging the hosting ranks somewhere they do not watch.

## Roles, Feedback, Reports and Suggestions

- **`-role @user <role>`** ([`cogs/roles.py`](./cogs/roles.py)) toggles a role on or off, the way Circle's `c!role` does. Anybody may use it, but only for roles **below their own highest role**. Jensyy is the exception: he can hand out anything below LAPD Management's own top role. Logged in <#1537685207761821757>.
- **`-feedback @officer <1-10> <reason>`** ([`cogs/feedback.py`](./cogs/feedback.py)) records officer feedback, DMs the officer, and posts it to <#1537685207761821757> with the officer's running average. `-feedbacks @officer` shows their history. One rating per officer per hour, per person.
- **`-report @user <reason>`** ([`cogs/reports.py`](./cogs/reports.py)) files a report in <#1538042033581723749>. The invoking message is deleted and the reporter gets a DM receipt. Each report carries an **Open Ticket With User** button that opens a ticket holding the reporter and the Office of The Chief; the button retires once used. `-reportlookup RP-12` pulls one back up.
- **`-suggest <idea>`** ([`cogs/suggestions.py`](./cogs/suggestions.py)) posts to <#1210582193395732510> with a suggestion ID and up/down vote reactions. The Office of The Chief rules on it with `-approved <id> [response]` or `-reject <id> [response]`, which recolours the original post, DMs the author, and logs the decision.

## Text-to-Speech

[`cogs/tts.py`](./cogs/tts.py) reads out messages in the channels bound by `-join` or `-tts on`, mixed over any music that is playing.

- The default `natural` engine renders speech through Google Translate's TTS service, the same one the well-known TTS bots use. Pick the accent with `-ttslang` (for example `en-GB`).
- `espeak` is the offline fallback, used automatically for a clip the network cannot render, and selectable with `-ttsengine espeak`.
- `-ttsspeed` and `-ttsvolume` apply to both engines; `-ttspitch` and `-ttsvoice` are espeak-only.

## Logging and Observability

- Sentry is initialized in [`bot_app.py`](./bot_app.py)
- bot logs are written to `log.txt`
- several features rely on persisted JSON/SQLite state for auditability and staff workflows

## Deployment Notes

This repo is structured for a long-running Linux host with PM2 or a similar process manager.

The included [`update.sh`](./update.sh) does:

```bash
git pull
pm2 restart bot
```

## Security Notes

- Never commit a real `.env`.
- The Discord console/Jishaku features should be restricted tightly.
- This repo stores operational data locally; back up the relevant JSON/SQLite files if the deployment matters.

## License

No license file is currently present in this repository. If this project is meant to be shared outside the current organization, add an explicit license.
