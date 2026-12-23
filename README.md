# Secret Santa

A small web app for running a Secret Santa by email. You list who's in the exchange and who can't draw whom. It draws the names, checks the draw, and emails each person their match through [Mailtrap](https://mailtrap.io). Nobody sees the matches, including you.

Santas can also ask the person they drew questions, and everyone can keep a wish list, all by replying to emails, without anyone learning who their Santa is. Nobody visits a website for this, and the app only makes outgoing connections, so it runs fine on a home server. It uses only Python's standard library and runs as one small Docker container.

**Contents**

- [Features](#features)
  - [The draw](#the-draw)
  - [Match emails](#match-emails)
  - [Questions by email](#questions-by-email)
  - [Wish lists](#wish-lists)
  - [Keeping the Santa secret](#keeping-the-santa-secret)
  - [The saved draw](#the-saved-draw)
  - [If an email fails](#if-an-email-fails)
- [Getting started](#getting-started)
  - [What you need](#what-you-need)
  - [Run it with Docker](#run-it-with-docker)
  - [Run it on Unraid](#run-it-on-unraid)
  - [Run it without Docker](#run-it-without-docker)
  - [Settings](#settings)
  - [Turn on questions and wish lists](#turn-on-questions-and-wish-lists)
  - [Try it out](#try-it-out)
- [Files](#files)

## Features

### The draw

You fill in the exchange on one page: its name, budget, date and a note for everyone, then each person's name and email. Two kinds of rules shape the draw:

- **Who can't draw each other** (couples, housemates): works both ways.
- **Last year**: for anyone you know, pick who they had last year, and they won't get that person again. It works one way: if Ann had Ben, Ben can still draw Ann.

Before sending, it checks that everyone gives one gift and gets one, that nobody drew themself, that every "can't draw each other" rule held, and that nobody has the same person as last year. If the rules make a draw impossible, it says so and sends nothing.

Afterwards the page shows the checks, each email's status and how each wish list is coming along, but never who drew whom.

![After the draw: the question relay is on, every check passed, all six emails were sent, and one person with a single wish list idea has been reminded once](docs/screenshots/result.png)

<details>
<summary>The setup form</summary>

![The setup form, filled in for a six-person exchange: the event's name, budget and date, everyone's name and email, three pairs who can't draw each other, two of last year's matches, and wish list reminders](docs/screenshots/setup.png)

</details>

### Match emails

Each person gets an email naming who they drew, with the budget, the date and your note. The subject leaves the name out ("Smith Family: your match is inside"), and later emails to a Santa call the person they drew "your match", so a lock-screen preview gives nothing away.

The "Gift ideas" you can type next to each person on the page go in their Santa's match email. With wish lists on, the match email also shows the list so far, and ends with a **How to reply** box and a **Get the latest wish list** button.

![Three emails at phone width: Ann's match email naming Finn, with his wish list so far; Finn's wish list request, with examples of how to reply; and Finn's updated list arriving at Ann, with two new ideas marked and one over the budget](docs/screenshots/emails.png)

### Questions by email

Santas can ask the person they drew questions without giving themselves away. Everything goes through the app's address:

- The match email says who they drew, plus "Questions for Finn? Reply to this email."
- **Ann replies** with a question. Finn gets "Your Secret Santa asks: …" from the app's address, and Ann gets a copy of exactly what Finn saw.
- **Finn replies** to that. Ann gets "Your match answered: …".
- They can keep going back and forth by replying.

![Three question emails: Finn gets "Your Secret Santa asks: What's your favourite Lego theme?" from the app's address; Ann gets Finn's answer, "Space! Anything with a rocket or a moon base."; and a question from Ann with a phone number in it comes back to her unsent, with the reason](docs/screenshots/emails-questions.png)

The page's "Questions by email" section shows whether the relay is on, when it last checked, and how many questions and answers it has passed on. It shows counts only, never who or what. It needs a Mailtrap inbound inbox: see [Turn on questions and wish lists](#turn-on-questions-and-wish-lists).

### Wish lists

Tick **Ask everyone for a wish list by email** before drawing (it needs the question relay). Then:

![Three wish list emails: Finn adds two ideas and gets his numbered list back, with the $50 Lego orchid marked over the $30 budget; Finn replies "remove 3" and the idea comes off; and Dan, with 1 idea of the 3 asked for, gets a reminder. Each ends with a How to reply box of examples](docs/screenshots/emails-lists.png)

- Along with their match, each person gets a "your wish list" email. They reply with gift ideas, one per line (bullets are fine), and can reply again any time to add more. "remove 2" (or "remove 4 from the list", or "remove new bike") takes an idea off, and "clear" starts over. A "remove" that matches nothing, or more than one idea, gets a note back instead of being saved as an idea. Each reply gets their list back, numbered, so they can see how it was read.
- **How to reply:** the wish list emails, reminders and confirmations end with a box of examples: adding ideas (with a price and link), adding a price or link to an idea already there, removing by number or name, starting over, and seeing the list. Emails to a Santa (the match email and their match's list) have one for asking a question and getting the latest list.
- **Prices and links:** a price ("$25", "about $30", "$20-30", "40 dollars") and a link typed with an idea are kept with it, on the same line or on the line under it. Santas see the price next to the idea and the link as "See it on amazon.com"; long links are kept whole. Typing an idea that's already on the list, with a price or link this time, adds them to it. When the event has a budget, ideas priced above it are marked "over budget", and the person is told which ones.
- Each Santa gets their match's list by email once it has gone 10 minutes without a change, so a burst of edits makes one email. Ideas added since the Santa last saw the list are marked NEW. Nobody else sees a list.
- **The latest list on demand:** every email to a Santa (the match email, list updates, answers, "your question was sent") has a **Get the latest wish list** button. It opens a short email to the relay that they just send, and the list comes right back. Replying "list" to any of those emails does the same.
- **Reminders:** anyone with fewer than the number of ideas you set is reminded every few days, up to the number of times you set. Reminders only go out between 9am and 8pm (in the time zone `TZ` sets). **Remind now**, under the result, reminds everyone who's short straight away.
- The result table shows each person's idea count and reminders, but never what's on a list. You can change the reminder settings after the draw; they apply to the saved draw right away. Set the number of ideas to 0 to stop reminders.

### Keeping the Santa secret

- Everything goes out from the app's address with Reply-To set to the inbound inbox, so nobody sees anyone else's address.
- From each reply it keeps only what was typed. It drops the quoted email underneath and "Sent from my iPhone". Every email the relay sends starts with "Reply above this line", and it cuts there.
- **Signatures**, including the ones an email app adds by itself, are cut four ways:
  - Most apps (Gmail, Outlook, iPhone Mail, Thunderbird, Yahoo, Samsung, Proton) mark their signature in the email's HTML, and the relay reads that copy so the signature is left out.
  - A sign-off near the end ("Thanks,", "Best regards", "Love, Mom", "-Ann") is cut along with the few short lines under it.
  - For apps that mark nothing (Apple Mail on a Mac, for one), the relay learns: once two emails from someone end with the same short lines, those lines are cut from then on. Wish list replies and the list button teach it, so it usually knows a Santa's signature before their first question. Lines saved as ideas before that come off the list. Only fingerprints of the lines are kept, never the words.
  - Wish list lines that are only a phone number, an email address or the person's own name aren't saved as ideas.
- A question that still has the Santa's name (or part of it), their email, or any phone number or email address in it **isn't sent**. The Santa gets it back with the reason. A name that's also a common word (Will, May) can trip this; rewording fixes it. If it's their own signature, sending the question again (reworded a little) teaches the relay to leave it off.
- Attachments aren't passed on, only text.
- Out-of-office and other automatic replies are ignored. One conversation can carry 25 messages a day, so two auto-responders can't loop.
- A reply from an address other than the one the email went to isn't passed on, and the sender is told. Mail to the inbox from anyone outside the draw is dropped.
- Handled messages are deleted from Mailtrap, so the inbox doesn't fill up with spoilers. Only the relay's own mail is deleted (mail with one of its codes, or from someone in the draw). If the inbox takes a whole domain's mail, everything else is left alone. Mailtrap keeps unread mail for a few days (3 on the free plan), so don't leave the app stopped for longer than that during the exchange.

### The saved draw

A draw that sends email is saved in `DATA_DIR/state.dat`. That lets **Send again** and the relay keep working after a restart. The file is scrambled so a glance doesn't spoil it, but it isn't encrypted, so don't go looking if you're playing. A dry run isn't saved.

Drawing again while a draw is saved asks first: everyone gets a new match, and replies to the old emails stop working. **Forget this draw**, under the result, deletes the matches once the exchange is over.

### If an email fails

The page lists each person's email status. **Retry** sends the same match again, as does **Send again** if someone lost theirs. If the relay can't pass a question on, it tries again on each check, up to 5 times.

## Getting started

### What you need

- **Somewhere that stays on** for the whole exchange, since questions and wish list replies can arrive any time: a home server running Docker or Unraid, or any machine with Python 3.
- **A Mailtrap account.** For real email, add a sending domain in Mailtrap and verify it (Mailtrap lists the DNS records to add), then make an API token that can send from it. The app sends from `MAILTRAP_FROM_EMAIL`, an address on that domain. Questions and wish lists also need a Mailtrap inbound inbox; see [Turn on questions and wish lists](#turn-on-questions-and-wish-lists).

Without Mailtrap settings, the app runs as a dry run: it draws and checks but sends nothing, which is a fine way to look around first.

### Run it with Docker

1. Make a settings file named `.env`: copy [.env.example](.env.example) and fill it in (see [Settings](#settings)).
2. Start it:

   ```bash
   docker run -d --name secret-santa --restart unless-stopped \
     -p 8765:8765 --env-file .env -v secret-santa-data:/data \
     ghcr.io/superdupa11/secret-santa:latest
   ```

   Or, in a copy of this repo, `docker compose up -d` does the same with [compose.yaml](compose.yaml).
3. Open `http://<the machine's address>:8765`.

The saved draw lives in the `secret-santa-data` volume, so it survives updates. To update, pull the new image and start the container again: `docker compose pull && docker compose up -d`, or with plain Docker, `docker pull` the image, `docker rm -f secret-santa`, and rerun the command above.

The image is built for amd64 and arm64. To build it yourself instead: `docker build -t secret-santa .`

The container runs as user 99, group 100 (`nobody:users` on Unraid). A named volume, like the one above, just works. To keep the draw in a folder on the host instead, run `chown 99:100` on that folder before mounting it at `/data`. If the app can't save there, it stops and its log (`docker logs secret-santa`) says so.

**Set `ADMIN_PASSWORD`.** The page stays up for the whole exchange, and without a password, anyone who can reach it can draw again.

### Run it on Unraid

1. **Make its folder.** In the Unraid terminal:
   ```bash
   mkdir -p /mnt/user/appdata/secret-santa && chown 99:100 /mnt/user/appdata/secret-santa
   ```
2. On the **Docker** tab, click **Add Container** and fill in:

   | Field | Value |
   | --- | --- |
   | Name | `secret-santa` |
   | Repository | `ghcr.io/superdupa11/secret-santa:latest` |
   | Network Type | `Bridge`, or `Custom: br0` to give it its own address on your network |
   | WebUI | `http://[IP]:[PORT:8765]/` |
   | Icon URL | `https://raw.githubusercontent.com/twitter/twemoji/master/assets/72x72/1f381.png` |

3. Use **Add another Path, Port, Variable, Label or Device** for each of these:
   - **Path:** container path `/data`, host path `/mnt/user/appdata/secret-santa`.
   - **Port** (Bridge only): container port `8765`, host port `8765`, or any free one.
   - **Variable**, one per setting: the key is the setting's name, like `MAILTRAP_API_TOKEN`. Add at least `MAILTRAP_API_TOKEN`, `MAILTRAP_FROM_EMAIL` and `ADMIN_PASSWORD`, plus the `MAILTRAP_INBOUND_…` ones for questions and wish lists. Unraid sets `TZ` to the server's time zone by itself.

     Or keep the settings out of the template: save them as `secret-santa.env` in the folder from step 1 (`chown 99:100` and `chmod 600` it), and add just one Variable, `ENV_FILE`, set to `/data/secret-santa.env`.
4. Click **Apply**, then open it with **WebUI** in the container's menu. Turn on **Autostart** on the Docker tab so it comes back after a reboot.

To update, use **Force Update** in the container's menu (in Advanced View) or the update link the Docker tab shows when a new image is out. The saved draw stays in the folder.

### Run it without Docker

```bash
python3 test_santa.py          # optional; sends nothing
python3 app.py
```

Then open http://127.0.0.1:8765. It reads `.env` from its own folder and saves the draw in `data/`. To open it from a phone on the same Wi-Fi, start it with `HOST=0.0.0.0 python3 app.py` and use the computer's address.

### Settings

Set these as environment variables (`--env-file`, `-e`, or Unraid's Variables) or as `KEY=value` lines in `.env`. Anything already in the environment wins over the file.

| Setting | What it does |
| --- | --- |
| `MAILTRAP_API_TOKEN`, `MAILTRAP_FROM_EMAIL` | Sending. Without both, it's a dry run: it draws and checks but sends nothing. |
| `MAILTRAP_INBOX_ID` | Send to that Mailtrap sandbox inbox instead of to people. Leave it out for real email. |
| `MAILTRAP_FROM_NAME` | Optional; "Secret Santa" by default. |
| `MAILTRAP_INBOUND_INBOX_ID`, `MAILTRAP_INBOUND_ADDRESS` | Turn the question relay on (see below). |
| `MAILTRAP_INBOUND_TOKEN` | Optional: a Mailtrap token for the inbound inbox, if `MAILTRAP_API_TOKEN` can't read it. |
| `RELAY_POLL_SECONDS` | How often to check for replies; 60 by default. |
| `ADMIN_PASSWORD` | A password for the page (any user name). |
| `TZ` | The time zone wish list reminders follow, such as `America/New_York`. UTC by default in Docker; the computer's own otherwise. |
| `ENV_FILE` | Read the settings from this file instead of `.env`. |
| `DATA_DIR` | Where the draw is saved; `data/` without Docker, `/data` in the container. |

The badge at the top of the page shows the mode: "Dry run", "Mailtrap test inbox" or "Live email".

### Turn on questions and wish lists

1. In Mailtrap, open **Inbound**, create a folder, then create an inbox in it. Mailtrap gives it an address like `secret-santa-1a2b3c4d@inbound-mailtrap.io`.
2. Put its id and address in the settings:
   ```
   MAILTRAP_INBOUND_INBOX_ID=123456
   MAILTRAP_INBOUND_ADDRESS=secret-santa-1a2b3c4d@inbound-mailtrap.io
   ```
   The id is the number in the inbox's URL in Mailtrap. If the sending token can't read the inbox (the page says "Mailtrap inbound said 403"), make a token that can and set it as `MAILTRAP_INBOUND_TOKEN`.
3. Restart the container (or the app), so it reads the new settings.
4. Check it, before you draw. This emails the relay's own inbox once, reads it back and deletes it, so nobody else gets anything:
   ```bash
   docker exec secret-santa python app.py --check-relay    # in Docker (on Unraid, in its terminal)
   python3 app.py --check-relay                            # without Docker
   ```
5. **Draw after that.** Only emails sent with the relay on can be replied to, so a draw from before it was on needs a new draw (and everyone gets a new match).

### Try it out

To see the emails without sending any to people, set `MAILTRAP_INBOX_ID` to a Mailtrap sandbox inbox, and every email lands there instead.

To test the whole thing on yourself, including replies, draw with three made-up people who all have your own email address. Use names like Alpha, Bravo and Charlie: a question that contains the sender's name is held back, so avoid names like "Test" that you'd type. Reply to the emails as each of them, then use **Forget this draw**.

## Files

| File | What it does |
| --- | --- |
| `app.py` | The web server, its API, the saved draw and the relay loop |
| `santa.py` | The draw, the rules and the check |
| `mailer.py` | Mailtrap sending, every email's wording, the modes |
| `relay.py` | Reading replies from Mailtrap, keeping only the new text, editing wish lists, deciding who gets what |
| `store.py` | Saving the draw, scrambled |
| `index.html` | The page. It saves what you type in the browser, so a reload keeps it. |
| `test_santa.py` | Tests, using fakes in place of Mailtrap |
| `Dockerfile`, `compose.yaml` | The container image, and running it with Docker Compose |
| `.env.example` | Every setting, to copy to `.env` |
| `.github/workflows/docker.yml` | Runs the tests, then builds the image and publishes it to `ghcr.io` on each push to `main` |
| `docs/screenshots/` | The screenshots in this README, made with sample names and no email sent |
