# Secret Santa

A small web app. You list who's in the exchange and who can't draw whom. It draws the names, checks the draw, and emails each person their match through Mailtrap. Nobody sees the matches, including you.

Santas can also **ask the person they drew questions by email**, without giving themselves away. They reply to their match email, and the app passes the question on from its own address. The answer comes back the same way. Nobody visits a website for this: it all happens in email, and the app only makes outgoing connections, so it runs fine on a home server.

It uses only Python's standard library, so there's nothing to install.

## Run it on Unraid (for the whole exchange)

The relay has to be running for as long as people might ask questions, so it lives in a container on the server:

```bash
./deploy-unraid.sh              # copy the code, build the image, (re)start the container
./deploy-unraid.sh --push-env   # same, and replace the server's settings with this folder's .env
./deploy-unraid.sh --stop       # stop it once the exchange is over (the saved draw stays on disk)
```

First put your server's details in `deploy.local`, next to the script. Git ignores that file, so they stay on this machine:

```bash
SANTA_IP=192.168.1.50                  # required: the container's own address on the network
UNRAID_HOST=unraid                     # the server's ssh name (an entry in ~/.ssh/config); unraid by default
SANTA_DIR=/mnt/user/appdata/SecretSanta   # where it keeps everything; this is the default
SANTA_NETWORK=br0                      # the Docker network; br0 by default
SANTA_TZ=America/New_York              # the time zone reminders follow; UTC by default
```

It runs as `secret-santa` at **http://SANTA_IP:8765** and restarts unless you stop it. On the server, everything is in `SANTA_DIR`:

| Path | What it is |
| --- | --- |
| `secret-santa.env` | The settings below. The first deploy copies `.env` here; edit it on the server after that, then rerun the deploy. |
| `data/state.dat` | The saved draw. |
| `src/` | The code the image is built from. |

`ADMIN_PASSWORD` in the settings puts a password on the page (any user name). Set it: on the server the page is up for weeks.

## Run it on this Mac

```bash
python3 test_santa.py          # optional; sends nothing
python3 app.py
```

Then open http://127.0.0.1:8765. From a phone on the same Wi-Fi, start it with `HOST=0.0.0.0 python3 app.py` and use the Mac's address.

## Settings

Set these in the environment, or as `KEY=value` lines in `.env` (on the server: `secret-santa.env`). Anything set in the shell wins over the file.

| Setting | What it does |
| --- | --- |
| `MAILTRAP_API_TOKEN`, `MAILTRAP_FROM_EMAIL` | Sending. Without both, it's a dry run: it draws and checks but sends nothing. |
| `MAILTRAP_INBOX_ID` | Send to that Mailtrap test inbox instead of to people. Leave it out for real email. |
| `MAILTRAP_FROM_NAME` | Optional; "Secret Santa" by default. |
| `MAILTRAP_INBOUND_INBOX_ID`, `MAILTRAP_INBOUND_ADDRESS` | Turn the question relay on (see below). |
| `MAILTRAP_INBOUND_TOKEN` | Optional: a Mailtrap token for the inbound inbox, if `MAILTRAP_API_TOKEN` can't read it. |
| `RELAY_POLL_SECONDS` | How often to check for replies; 60 by default. |
| `ADMIN_PASSWORD` | Optional password for the page. |
| `DATA_DIR` | Where the draw is saved; `data/` here, `/data` in the container. |

With a real sending key in `.env`, the app sends **real email** from `MAILTRAP_FROM_EMAIL`, an address on a domain you've verified in Mailtrap. The badge at the top of the page shows the mode.

## Questions by email

### Setting it up (once)

1. In Mailtrap, open **Inbound**, create a folder, then create an inbox in it. Mailtrap gives it an address like `secret-santa-1a2b3c4d@inbound-mailtrap.io`.
2. Put its id and address in the settings:
   ```
   MAILTRAP_INBOUND_INBOX_ID=123456
   MAILTRAP_INBOUND_ADDRESS=secret-santa-1a2b3c4d@inbound-mailtrap.io
   ```
   The id is the number in the inbox's URL in Mailtrap. If the sending token can't read the inbox (the page says "Mailtrap inbound said 403"), make a token that can and set it as `MAILTRAP_INBOUND_TOKEN`.
3. Restart the app (on the server: rerun `./deploy-unraid.sh`).
4. Check it, before you draw. This emails the relay's own inbox once, reads it back and deletes it, so nobody else gets anything:
   ```bash
   ssh <server> docker exec secret-santa python app.py --check-relay  # on the server
   python3 app.py --check-relay                                       # on this Mac
   ```
5. **Draw after that.** Only emails sent with the relay on can be replied to, so a draw from before it was on needs a new draw (and everyone gets a new match).

The page's "Questions by email" section shows whether it's on, when it last checked, and how many questions and answers it has passed on. It shows counts only, never who or what.

### What people see

- The match email says who they drew, as before, plus "Questions for Ben? Reply to this email."
- **Ann replies** with a question. Ben gets "Your Secret Santa asks: …" from the app's address, and Ann gets a copy of exactly what Ben saw.
- **Ben replies** to that. Ann gets "Your match answered: …".
- They can keep going back and forth by replying.

### Trying it out

To test it on yourself, draw with three made-up people who all have your own email address (names like Alpha, Bravo and Charlie: a question that contains the sender's name is held back, so avoid names like "Test" that you'd type). Reply to the emails as each of them, then use **Forget this draw**.

### How it keeps the Santa secret

- Everything goes out from the app's address with Reply-To set to the inbound inbox, so nobody sees anyone else's address.
- From each reply it keeps only what was typed. It drops the quoted email underneath and "Sent from my iPhone". Every email the relay sends starts with "Reply above this line", and it cuts there.
- **Signatures**, including the ones an email app adds by itself, are cut four ways:
  - Most apps (Gmail, Outlook, iPhone Mail, Thunderbird, Yahoo, Samsung, Proton) mark their signature in the email's HTML, and the relay reads that copy so the signature is left out.
  - A sign-off near the end ("Thanks,", "Best regards", "Love, Mom", "-Ann") is cut along with the few short lines under it.
  - For apps that mark nothing (Apple Mail on a Mac, for one), the relay learns: once two emails from someone end with the same short lines, those lines are cut from then on. Wish list replies and the list button teach it, so it usually knows a Santa's signature before their first question. Lines saved as ideas before that come off the list. Only fingerprints of the lines are kept, never the words.
  - Wish list lines that are only a phone number, an email address or the person's own name aren't saved as ideas.
- A question that still has the Santa's name (or part of it), their email, or any phone number or email address in it **isn't sent**. The Santa gets it back with the reason. A name that's also a common word (Will, May) can trip this; rewording fixes it. If it's their own signature, sending the question again (reworded a little) teaches the relay to leave it off.
- Attachments aren't passed on, only text.
- Emails to a Santa call the person they drew "your match", so a lock-screen preview doesn't show the name.
- Out-of-office and other automatic replies are ignored. One conversation can carry 25 messages a day, so two auto-responders can't loop.
- A reply from an address other than the one the email went to isn't passed on, and the sender is told. Mail to the inbox from anyone outside the draw is dropped.
- Handled messages are deleted from Mailtrap, so the inbox doesn't fill up with spoilers. Only the relay's own mail is deleted (mail with one of its codes, or from someone in the draw). If the inbox takes a whole domain's mail, everything else is left alone. Mailtrap keeps unread mail for a few days (3 on the free plan), so don't leave the container stopped for longer than that during the exchange.

## Wish lists

Tick **Ask everyone for a wish list by email** before drawing (it needs the question relay). Then:

- Along with their match, each person gets a "your wish list" email. They reply with gift ideas, one per line (bullets are fine), and can reply again any time to add more. "remove 2" (or "remove 4 from the list", or "remove new bike") takes an idea off, and "clear" starts over. A "remove" that matches nothing, or more than one idea, gets a note back instead of being saved as an idea. Each reply gets their list back, numbered, so they can see how it was read. The wish list emails, reminders and confirmations end with a **How to reply** box: an example for adding ideas (with a price and link), adding a price or link to an idea already there, removing by number or name, starting over, and seeing the list. Emails to a Santa (the match email and their match's list) have one for asking a question and getting the latest list.
- **Prices and links:** a price ("$25", "about $30", "$20-30", "40 dollars") and a link typed with an idea are kept with it, on the same line or on the line under it. Santas see the price next to the idea and the link as "See it on amazon.com"; long links are kept whole. Typing an idea that's already on the list, with a price or link this time, adds them to it. When the event has a budget, ideas priced above it are marked "over budget", and the person is told which ones.
- Each Santa gets their match's list by email once it has gone 10 minutes without a change, so a burst of edits makes one email. Ideas added since the Santa last saw the list are marked NEW. Nobody else sees a list.
- **The latest list on demand:** every email to a Santa (the match email, list updates, answers, "your question was sent") has a **Get the latest wish list** button. It opens a short email to the relay that they just send, and the list comes right back. Replying "list" to any of those emails does the same.
- Anyone with fewer than the number of ideas you set is reminded every few days, up to the number of times you set. Reminders only go out between 9am and 8pm (in the container's time zone, `SANTA_TZ`). **Remind now**, under the result, reminds everyone who's short straight away.
- The result table shows each person's idea count and reminders, but never what's on a list. You can change the reminder settings after the draw; they apply to the saved draw right away. Set the number of ideas to 0 to stop reminders.

The "Gift ideas" you can type next to each person is separate: it still goes in their Santa's match email.

## Rules

- **Who can't draw each other** (couples, housemates): works both ways.
- **Last year**: for anyone you know, pick who they had last year, and they won't get that person again. It works one way: if Ann had Ben, Ben can still draw Ann.

## What it checks

Before sending, it checks that everyone gives one gift and gets one, that nobody drew themself, that every "can't draw each other" rule held, and that nobody has the same person as last year. If the rules make a draw impossible, it says so and sends nothing.

## The saved draw

A draw that sends email is saved in `DATA_DIR/state.dat`. That lets **Send again** and the relay keep working after a restart. The file is scrambled so a glance doesn't spoil it, but it isn't encrypted, so don't go looking if you're playing. A dry run isn't saved.

Drawing again while a draw is saved asks first: everyone gets a new match, and replies to the old emails stop working. **Forget this draw**, under the result, deletes the matches once the exchange is over.

## If an email fails

The page lists each person's email status. **Retry** sends the same match again, as does **Send again** if someone lost theirs. If the relay can't pass a question on, it tries again on each check, up to 5 times.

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
| `Dockerfile`, `deploy-unraid.sh` | The container, and building and running it on the Unraid server |
