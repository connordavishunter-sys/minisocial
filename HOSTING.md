# Putting MiniSocial on the internet

This guide runs MiniSocial on a Linux laptop or PC at home and lets people reach it
through **Cloudflare Tunnel**. You don't open any ports on your router, your home IP
address stays hidden, and visitors get HTTPS for free.

Rough time: 30–60 minutes. You need a free Cloudflare account. A permanent address
also needs a domain name added to Cloudflare (from about $10 a year).

---

## 1. Before you go online

1. Start it on the laptop: `python3 server.py`, then open http://127.0.0.1:8000.
2. **Sign up first.** The first account on a new site becomes the admin (the shield icon in the header).
   On a site that already has accounts, the oldest account became the admin when you
   upgraded. Change it with `python3 server.py make-admin USERNAME`.
3. In **Admin → Site**, check **Who can sign up** is **Invite only** (the default).
4. In **Admin → Invites**, create invite links for the people you want to join.
   From a terminal you can also run `python3 server.py invite`.

## 2. Keep the laptop awake

The site stops when the laptop sleeps.

- Plug it in and set the power mode to **Performance**.
- Turn off automatic suspend while plugged in (Settings → Power).
- To keep it running with the lid closed, edit `/etc/systemd/logind.conf` and set:

  ```
  HandleLidSwitchExternalPower=ignore
  ```

  then run `sudo systemctl restart systemd-logind` (or reboot).

**btrfs tip:** before the very first start, run `chattr +C` on the MiniSocial folder so
the database doesn't become fragmented. It only affects files created afterwards.

## 3. Start MiniSocial automatically

From the MiniSocial folder, run:

```bash
./update.sh setup
loginctl enable-linger $USER
```

`setup` installs two systemd services, `minisocial@blue` and `minisocial@green`, and starts
the blue one. They run the same folder; having two is what makes updates seamless (see
"Updating" in section 6). If you already had a `minisocial.service` from an earlier
version of this guide, `setup` replaces it and copies its `Environment=` settings over.
The site is down for about a second during that switch, once.

`loginctl enable-linger` keeps it running when you're logged out.

Your settings live in `minisocial.env` in the MiniSocial folder, one `NAME=value` per line.
`setup` creates it, and git ignores it. After changing it, run `./update.sh --no-pull`
to apply it without downtime.

Other useful commands:

```bash
./update.sh status
```
```bash
journalctl --user -u 'minisocial@*' -f
```

The first shows which copy is running. The second follows the server's output.

**Settings for `minisocial.env`:**

| Setting | What it does |
|---|---|
| `TRUST_PROXY=1` | Use only behind the tunnel. Login limits then apply per visitor, and cookies are marked secure. |
| `BACKUP_DIR=…` | Where backups go. Pick another disk or a synced folder (see section 5). |
| `BACKUP_EVERY_HOURS=24` | How often to back up automatically. `0` turns it off. |
| `BACKUP_KEEP=7` | How many backups to keep. |
| `PORT=8000` | The port. Keep `HOST` at its default (`127.0.0.1`) so only the tunnel can reach it. |
| `ACCESS_LOG=1` | Log every request (address, page, status) to the journal. Off by default, because the log would show who messages whom; the welcome screen tells members IP addresses aren't saved, so turn it on only briefly to debug something. Errors are always logged. |

## 4. Cloudflare Tunnel

Install `cloudflared`. Follow Cloudflare's instructions for your distribution:
https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/

### Quick test (temporary address)

```bash
cloudflared tunnel --url http://127.0.0.1:8000
```

It prints an address like `https://random-words.trycloudflare.com`. Open it on your
phone using mobile data to check that it works. The address changes every time, so
use this only for testing.

### Permanent address (needs a domain on Cloudflare)

```bash
cloudflared tunnel login
cloudflared tunnel create minisocial
cloudflared tunnel route dns minisocial social.example.com
```

Create `~/.cloudflared/config.yml`, using the tunnel id that `create` printed:

```yaml
tunnel: <TUNNEL-ID>
credentials-file: /home/YOU/.cloudflared/<TUNNEL-ID>.json
ingress:
  - hostname: social.example.com
    service: http://127.0.0.1:8000
  - service: http_status:404
```

Test it with `cloudflared tunnel run minisocial`. Then make it start on boot:

```bash
sudo cloudflared --config /home/YOU/.cloudflared/config.yml service install
sudo systemctl start cloudflared
```

Invite links created in Admin → Invites use whatever address you opened the admin page
from, so open it at your real address before copying them.

**Upload size:** Cloudflare's free plan refuses uploads over 100 MB. Set `MAX_FILE`
near the top of `server.py` to `100 * MB` or less, so people get a clear message
instead of a failed upload.

### Only for friends? Tailscale instead

If everyone who uses the site is willing to install the Tailscale app, run it on the
laptop and share it with them. Nobody else on the internet can reach the site.
https://tailscale.com/kb/

## 5. Backups

MiniSocial backs itself up every 24 hours while it runs. Each backup contains:

- `BACKUP_DIR/2026-12-09_031500/social.db`: the database (accounts, posts, messages…)
- `BACKUP_DIR/2026-12-09_031500/avatars/`: profile pictures
- `BACKUP_DIR/files/`: every uploaded file, stored once and shared by all backups

It keeps the newest 7. You can also press **Back up now** in Admin → Site, or run
`python3 server.py backup`.

**A backup on the laptop's own disk won't help if the laptop is lost or its disk dies.**
Point `BACKUP_DIR` at a USB drive, or at a folder that Syncthing, Nextcloud or Dropbox
copies elsewhere.

### Restoring

1. Stop MiniSocial: `./update.sh stop`.
2. Move the current `social.db` and `uploads/` aside, for example by renaming them to `*.old`.
3. Copy `BACKUP_DIR/<date>/social.db` into the MiniSocial folder.
4. Create `uploads/blobs/` and copy everything from `BACKUP_DIR/files/` into it.
5. Copy `BACKUP_DIR/<date>/avatars/` to `uploads/avatars/`.
6. Start it again: `./update.sh start`.

## 6. Running the site

- **Reports:** members can report posts, replies, messages and accounts. They show up
  in Admin (the shield icon) with a red badge. From there you can delete the content, suspend the
  person, or dismiss the report.
- **Suspending** logs the person out, stops them logging in, and hides their posts,
  replies and profile. You can undo it from Admin → Users.
- **Site rules:** every new account sees the rules once, on its first login, together with
  what admins can see and how data is stored. They must press **I agree** (or log out) to
  continue. Edit the rules in Admin → Site; the other two parts are written by the site
  itself so they stay accurate. Members can reread everything from Settings, and visitors
  from the link under the login box. Accounts that existed before this feature don't see the popup.
- **Forgotten passwords:** the site doesn't send email, so in Admin → Users press
  **Reset password** next to the person and send them the link privately (a text or chat
  message). It works once, for 24 hours, and logs them out everywhere else. Making a new
  link cancels the old one. For your own account, or another admin's, run
  `python3 server.py reset-password NAME` on the laptop.
- **Login protection:** after 10 wrong passwords in 15 minutes, from one visitor or for
  one username, logins pause for a while. Signups are limited to 5 an hour per visitor.
- **Updating MiniSocial:** run `./update.sh` in the MiniSocial folder. With no downtime it:
  1. pulls the latest code from GitHub and checks `server.py` for typos;
  2. makes a backup;
  3. starts the new version alongside the old one on the same port, and waits until
     it reports it's ready;
  4. stops the old one, which first finishes any requests it's in the middle of,
     uploads included (it waits up to 60 seconds).

  If the new version fails at any step, the old one keeps running and the folder is put
  back to the code that's running, so a reboot won't pick up the broken version.
  The script prints a command to go back to the previous version if you need to.

  The database upgrades itself when the new version starts. While both versions run, for
  a second or two, the old one keeps working, because upgrades only ever add tables and
  columns. Keep it that way: an update that renames or removes a column needs a normal
  stop and start (`./update.sh stop`, `git pull`, `./update.sh start`).

  The login limits are kept in memory, so they reset with each update.
