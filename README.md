# MiniSocial

A small social network with a chronological feed (newest first, no algorithm) and a personal Drive.
Backend: Python standard library + SQLite. Frontend: plain HTML, CSS and JavaScript. Nothing to install.

## Run

```bash
python3 server.py
```

Then open http://127.0.0.1:8000. Use `PORT=9000 python3 server.py` for another port.

Requires Python 3.8+.

## Features

- Accounts, profiles with avatar and bio, follow / Following feed
- Posts and replies with rich text (bold, italic, strike, code, links, quotes, lists), `@mentions` and `#hashtags`
- Likes, notifications (likes, replies, mentions, follows), "new posts" banner
- Search posts, people and hashtags (🔍); results stay newest first
- Bookmarks: save posts to a private list (🔖)
- Direct messages (💬): private one-to-one chats with unread badges, "Seen" receipts and live updates.
  Attach files from your Drive: DM files open only for the two people in the conversation
- Block and mute (on a profile; manage them in Settings). Block hides both people from each other and stops
  follows, likes, replies, mentions and messages. Mute is one-way and silent: their posts leave your feeds
  (not their profile) and their notifications and messages stop counting as unread
- Light / dark theme: Auto follows your device, or pick one (🌓 in the header, or Settings)
- Edit and delete your own posts; change password; delete account
- Drive: folders, text files, upload files or whole folders, rename, delete, download (folders as .zip)
- Attach Drive files to posts and replies: media thumbnails with a viewer, other files as downloads

## Files

- `server.py`: the whole backend
- `static/`: `index.html`, `style.css`, `app.js`
- `social.db` and `uploads/` are created on first run (not committed)

Limits (file size, storage per user, post length) are set near the top of `server.py`.
