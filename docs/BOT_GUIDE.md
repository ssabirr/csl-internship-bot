# Internship Bot Guide

Everything needed to write a README: what the bot does, how to read its posts, how it works, and how to run or change it.

## What it does

PantherWatch finds new internships and posts them to Discord. It runs on GitHub Actions, so no computer or server has to stay on.

- Checks for new internships about once an hour.
- Posts jobs listed in the last 5 days, in every field, with no daily limit.
- Combines similar jobs into one post, and keeps every application link.
- Recognises when several sources list the same job, and posts it once.
- Remembers what it has posted, separately for each server, to avoid repeats.

## How to read a listing

![Old and new post design](images/new-post-design.png)

*Mock-up made with the bot's real formatting code and real listings.*

| Part of the post | What it means |
|---|---|
| **Blue text** | A link. It opens the application page. |
| **Bold name** | The company. |
| **Date at the bottom** | When the job was listed. In a grouped post, the newest one. |
| 📍 **Georgia** / 📍 **Remote** | At least one location is in Georgia, or the job is remote. Check the location: some remote jobs are limited to one country. |
| **Summer 2027**, **Bachelor's** | The term and the degree levels, when known. |

### Colors

| Color | Field |
|---|---|
| Blue | 💻 Software |
| Purple | 🤖 AI/ML/Data |
| Orange | 🔧 Hardware |
| Green | 📦 Product |
| Yellow | 📈 Quant |
| Gray | Field not known |

A grouped post uses the color of its most common field.

### Three kinds of posts

1. **One job.** The title and **Apply here** both open the application.
2. **One role, several openings.** Each location is its own link. A number such as "Austin, TX #2" means a second opening in the same place. If the openings differ, each is on its own line with its own details.
3. **One company, several roles.** Used when a company has 3 or more different roles in the same check. Titled, for example, "Progress Rail · 4 new roles". Click a role, or a location under it.

### Good to know

- The newest post in each check is at the bottom.
- Missing details mean the source didn't provide them. Only SimplifyJobs gives field and degree.
- A repeat can still slip through now and then, for example if a company posts the same job at two addresses.
- Jobs can close after they are posted. The company's page is always the final word.
- The bot does not check listings itself. Never pay to apply, and be careful with any page that asks for bank details.

## Where the listings come from

| Source | Details given |
|---|---|
| [SimplifyJobs/Summer2027-Internships](https://github.com/SimplifyJobs/Summer2027-Internships) | Company, title, link, locations, date, field, term, degree |
| [vanshb03/Summer2027-Internships](https://github.com/vanshb03/Summer2027-Internships) | Company, title, link, locations, date, season |

**Company job boards.** The bot also reads the public [Greenhouse](https://docs.greenhouse.io/job-board.html) job boards of companies that appear in the lists above. It keeps only internships in Georgia, or remote within the US, and skips jobs already posted. Boards that have had Georgia jobs are checked every hour, and the rest about every 6 hours. This gives company, title, link, locations, date and sometimes term.

## Where it posts

| Name in the code | Server |
|---|---|
| `gsu` | GSU CS club |
| `icna` | ICNA Technology Summer Internship (shown there as InternWatch) |
| `hub` | Shared server for friends |

## How it works

1. GitHub Actions starts `check_internships.py`.
2. It downloads both sources, checks some Greenhouse boards, and keeps open jobs from the last 5 days that a server hasn't had yet.
3. `job_match.py` removes jobs already posted from another source.
4. `post_format.py` groups the rest and builds the posts.
5. It posts to each server, oldest first. A problem in one server doesn't stop the others.
6. `save_state.sh` saves `posted.json`, the bot's memory, back to GitHub.
7. A 60-minute timer starts, then the next run begins.

### If something goes wrong

| Problem | What the bot does |
|---|---|
| Discord says "slow down" | Waits 5 minutes and retries, up to 3 times per server. The rest goes out on the next run. |
| Brief outage | Retries after 2, 5 and 10 seconds. |
| Discord rejects a listing | Drops only that listing. |
| More than 150 new jobs | Posts the oldest 150 and leaves the rest for the next run. |
| More than 1,000 new jobs | Stops without posting, because the memory file is probably damaged. |
| The timer breaks, or no success for 12 hours | Opens a GitHub issue and starts a new run. |

## Files

| File | Purpose |
|---|---|
| `check_internships.py` | Finds new jobs and posts them |
| `greenhouse.py` | Finds Georgia and remote internships on company job boards |
| `job_match.py` | Recognises the same job across sources |
| `post_format.py` | Grouping and appearance |
| `posted.json` | Memory of what was posted. Don't edit it by hand. |
| `save_state.sh` | Saves the memory to GitHub |
| `start_next_run.sh` | Starts the next hourly run |
| `watchdog.sh` | Alerts when the bot goes quiet |
| `.github/workflows/check.yml` | Runs the bot |
| `.github/workflows/watchdog.yml` | Runs the alert check |
| `tests/` | Automated tests |
| `docs/superpowers/` | Original design and plans |

## Settings

| Setting | Where | Now |
|---|---|---|
| How old a job can be | `MAX_LISTING_AGE_DAYS` in `check_internships.py` | 5 days |
| Most jobs per run | `PER_RUN_LISTING_LIMIT` | 150 |
| Servers | `DESTINATIONS` | 3 |
| Roles needed for a company post | `COMPANY_POST_MIN_ROLES` in `post_format.py` | 3 |
| Fields, emoji and colors | `FIELDS` in `post_format.py` | 5 fields |
| Boards checked every hour | `GEORGIA_BOARDS` in `greenhouse.py` | 26 companies |
| Time between runs | GitHub: Settings > Environments > `hourly-timer`. Must be at least 45. | 60 minutes |

The bot's Discord token is a GitHub Actions secret named `DISCORD_BOT_TOKEN`. Never put it in a file.

## Common tasks

**Run it now:** GitHub > Actions > *Check for new internships* > Run workflow.

**Catch up on older Georgia jobs:** do the same, but first type a number of days (1 to 60) in the box. That run also posts Georgia jobs from Greenhouse up to that old. It skips jobs already posted, and later runs go back to the 5-day limit. If the run fails partway, start it again with the same number to post the rest.

**Add a server**
1. Invite the bot with View Channels, Send Messages and Embed Links.
2. Turn on Discord's Developer Mode, right-click the channel and copy its ID.
3. Add a line to `DESTINATIONS`. An optional `"backfill": 30` posts the 30 newest jobs on the first run; without it, the channel starts empty.

**Run the tests** (no Discord token needed)

```
pip install -r requirements.txt pytest
python -m pytest
```

**Pause it:** GitHub > Actions > pick each of the two workflows > "..." > Disable workflow.
