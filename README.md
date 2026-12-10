# MiniSocial

A small social network with a chronological feed (newest first, no algorithm) and a personal Drive.
Backend: Python standard library + SQLite. Frontend: plain HTML, CSS and JavaScript. Nothing to install.

## Run

```bash
python3 server.py
```

Then open http://127.0.0.1:8000. Use `PORT=9000 python3 server.py` for another port.

The first account you create becomes the admin. To put the site on the internet safely
(tunnel, auto-start, backups), follow **[HOSTING.md](HOSTING.md)**.

Other commands:

```bash
python3 server.py backup             # save a backup now
python3 server.py invite             # print a new invite code
python3 server.py make-admin NAME    # give someone the admin role
python3 server.py reset-password NAME   # print a one-time link to set a new password
```

Once it runs as a service (HOSTING.md), `./update.sh` pulls the latest code from GitHub
and switches to it without taking the site down.

Requires Python 3.8+.

## Features

- Accounts, profiles with avatar and bio, follow / Following feed
- Icons from [Lucide](https://lucide.dev), stored locally in `static/icons.svg`
- Posts and replies with rich text (bold, italic, strike, code, links, quotes, lists), `@mentions` and `#hashtags`
- Likes, notifications (likes, replies, mentions, follows), "new posts" banner
- Search posts, people and hashtags; results stay newest first
- Bookmarks: save posts to a private list
- Direct messages: private one-to-one chats with unread badges, "Seen" receipts and live updates.
  The same formatting bar as posts. Edit or delete messages you sent (for both people; edits and
  deletions show up live). Attach files from your Drive: DM files open only for the two people in the conversation
- Block and mute (on a profile; manage them in Settings). Block hides both people from each other and stops
  follows, likes, replies, mentions and messages. Mute is one-way and silent: their posts leave your feeds
  (not their profile) and their notifications and messages stop counting as unread
- Light / dark theme: Auto follows your device, or pick one (the sun/moon icon in the header, or Settings)
- Edit and delete your own posts; change password; delete account
- Drive: folders, text files, upload files or whole folders, rename, delete, download (folders as .zip)
- Attach Drive files to posts and replies: media thumbnails with a viewer, other files as downloads

### Running the site
- Sign up by invite link (default), open to anyone, or closed. Set it in Admin (the shield icon)
- Admin page: handle reports, suspend or unsuspend accounts, grant admin, create and revoke invites,
  make one-time password reset links, edit the site rules
- New accounts see the site rules, what admins can see and how data is stored on their first login,
  and must agree before continuing
- Members can report posts, replies, direct messages and accounts
- Login protection: repeated wrong passwords pause logins per visitor and per username; signups are rate limited
- Automatic backups (database, files and avatars) every 24 h, keeping 7. Set `BACKUP_DIR` to another disk
- Security: a strict Content-Security-Policy (only the site's own scripts), no framing by other sites,
  a same-site check on every change, uploads that can't run in the browser, idle connections closed
  after 60 s, and no per-request logging unless `ACCESS_LOG=1`

## Files

- `server.py`: the whole backend
- `static/`: `index.html`, `style.css`, `app.js`, `boot.js` (applies the theme before the page draws), `icons.svg`
- `HOSTING.md`: going online with Cloudflare Tunnel, auto-start, backups and restoring
- `update.sh`: sets up the services and updates the site with no downtime
- `social.db`, `uploads/` and `backups/` are created when the site runs (not committed)

Limits (file size, storage per user, post length) are set near the top of `server.py`.
