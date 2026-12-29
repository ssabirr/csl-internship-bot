# PantherWatch: Internship Discord Bot

A Discord bot that finds new internships and posts them about once an hour.

This is just something I made for my friends and me. Internships fill up fast, and we were tired of refreshing the same lists every day. Now new ones come to us, so we can apply early. Most of us have been getting interviews from using it.

It currently posts to three Discord servers, including my university's CS club.

![Old and new post design](docs/images/new-post-design.png)

*Mock-up made with the bot's real formatting code and real listings.*

## What it does

- **Checks for new internships about every hour**, from two community-run lists and hundreds of company job boards.
- **Posts each job once.** The same job often shows up in several places under different links, so the bot works out which ones match.
- **Groups similar jobs.** In a test on 5 days of real data, 820 listings became about 310 posts, with every application link kept.
- **Highlights Georgia and remote jobs**, since most of us are in Atlanta.
- **Runs without a server.** It uses GitHub Actions, so it costs nothing to run.

## How it works

1. GitHub Actions starts the bot.
2. It downloads the latest listings and keeps the ones from the last 5 days.
3. It removes jobs it has already posted and matches duplicates across sources.
4. It groups what's left and posts it to each Discord server.
5. It saves what it posted, then sets a one-hour timer for the next run.

## Problems I ran into

| Problem | Solution |
|---|---|
| GitHub's hourly schedule really ran about every 7 hours | Each run now starts the next one using a one-hour timer, with the schedule as a backup |
| Discord blocked the bot for posting too fast | It waits 5 minutes and tries again instead of failing |
| One list hid its links behind a link shortener, so most of its recent jobs were being posted twice | The bot finds the real link and compares that |
| A crash partway through could cause repeat posts | Progress is saved after each server |
| If the bot stopped, nobody would notice | A separate check opens a GitHub issue and restarts it after 12 hours without a successful run |

## Built with

Python, GitHub Actions, the Discord API, the Greenhouse job board API, Bash and pytest (195 automated tests).

## Run the tests

```
pip install -r requirements.txt pytest
python -m pytest
```

## More details

The [bot guide](docs/BOT_GUIDE.md) explains how to read the posts, change the settings and add a server.

## Credits

Most listings come from [SimplifyJobs](https://github.com/SimplifyJobs/Summer2027-Internships) and [vanshb03](https://github.com/vanshb03/Summer2027-Internships). Thank you to everyone who keeps those lists up to date.
