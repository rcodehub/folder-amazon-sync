# Folder-Amazon-Sync

Folder-Amazon-Sync backs up a folder of photos, such as an Unraid share, to [Amazon Photos](https://www.amazon.com/photos). Your folders are rebuilt on Amazon Drive and each one gets its own album. It runs as a Docker container, and everything is done in its web dashboard: Amazon sign-in, settings, progress and the log.

> [!WARNING]
> **Amazon Photos has no public API.** Folder-Amazon-Sync signs in the way Amazon's apps do and uses the endpoints of Amazon's own web app. Amazon can change or block this at any time, and it may conflict with Amazon's terms of use. Keep another backup and start with a dry run.

> [!CAUTION]
> **Never expose the dashboard to the internet.** It can change settings, delete photos on Amazon and holds your Amazon sign-in. Don't forward its port or publish it through a reverse proxy or tunnel; use a VPN (for example WireGuard or Tailscale) for access from outside. Set a dashboard password even on your LAN.

> [!IMPORTANT]
> **Start with an empty Amazon Photos library if you can.** Matching photos, folders and albums already on Amazon has had little real-world testing. See [Starting with an existing Amazon library](docs/guide.md#starting-with-an-existing-amazon-library).

## Install on Unraid

Folder-Amazon-Sync is in **Community Applications**: open the **Apps** tab and search for *Folder-Amazon-Sync*.

1. Before the first start, create the Data folder for the container's user (`99:100`) in the Unraid terminal:

   ```bash
   mkdir -p /mnt/user/appdata/folder-amazon-sync && chown 99:100 /mnt/user/appdata/folder-amazon-sync
   ```

2. Install it, choose your **Photos folder**, and start it.
3. Open the **WebUI**. On the **Settings** tab set a password and check the **Amazon site** (`amazon.com` unless your account is on .ca, .co.uk, .de, .fr, .it or .es).
4. Moving from another container? Restore its backup first (**Settings → Backup and restore**).
5. Click **Sign in to Amazon** (below).
6. New installs start with **Dry run** on: check the **Run summary**, then turn it off on the Settings tab.

## Sign in to Amazon

Folder-Amazon-Sync registers once as a device on your Amazon account and gets a fresh session before every run, so nothing expires.

1. Click **Sign in to Amazon**, then **Open Amazon sign-in**, and sign in (including the second step).
2. Amazon ends on a "page not found" page at `https://www.amazon.<site>/ap/maplanding?...`. That is expected: copy the full address.
3. Paste it and click **Finish sign-in**.

The device shows up in your Amazon account as "<first name>'s Audible for iPhone". The sign-in gives full access to your Amazon account and is kept in the Data folder, so keep that folder private.

## Features

- **Backup or two-way sync:** your folder is the master, or photos added on Amazon (for example by the phone app) are downloaded too. You choose what happens to photos deleted on one side only: keep, delete, upload again, or ask.
- **Folders and albums:** each folder becomes an Amazon Drive folder and an Amazon Photos album (or one album per main folder, or none). Photos you move or rename keep their Amazon copy and follow along.
- **Only what changed is uploaded:** photos already on Amazon are matched by content, and files still being copied in wait.
- **Conflicts tab:** anything that needs a decision waits there, grouped by folder, with previews of both sides (HEIC and RAW included).
- **Safety:** a dry run first, deletions go to the Amazon trash, limits hold back mass deletions, and a busy Amazon slows the run down instead of failing it.
- **Dashboard:** run now, pause and stop, live progress, a run summary of every change, the log, explained settings, themes, update notices and a **What's new** history.
- **Tools:** verify every photo by checksum, re-upload missing photos, download from Amazon, backup and restore of the app's data, and a guarded **Delete everything on Amazon** and **Empty the Amazon trash** for a fresh start.

## How it works

- **Nothing in your folder is deleted or changed** unless you choose that on the Conflicts tab. It only writes there to save downloads (two-way sync or **Download from Amazon**).
- **By default nothing is deleted on Amazon.** Photos you delete here are kept on Amazon unless you choose to delete them there too, always into the Amazon trash and within the safety limits.

Every mode and setting is explained in **[docs/guide.md](docs/guide.md)**; the dashboard's API and security model are in [docs/dashboard.md](docs/dashboard.md).

## Updates

Folder-Amazon-Sync is in active development, so updates can come often. Unraid shows when one is out (apply it on the **Docker** tab), the dashboard says **Update available**, and clicking the version number shows what changed. The full history is in [CHANGELOG.md](CHANGELOG.md).

## Other Docker hosts

```bash
mkdir -p data && sudo chown 10001:10001 data && chmod 700 data
docker run -d --name Folder-Amazon-Sync --restart unless-stopped \
  -p 127.0.0.1:8080:8080 -v ./data:/data -v /path/to/photos:/photos \
  ghcr.io/rcodehub/folder-amazon-sync:latest
```

Then open `http://<host>:8080` (publish the port on your LAN address instead of `127.0.0.1` if needed, never on the internet). Optional starting values can come from an env file (see [.env.example](.env.example)).

## Limitations

- Unofficial API (see the warning above).
- One folder and one Amazon account per container; run a second container for more.
- The first run uploads every photo Amazon doesn't have yet. **Upload hours**, a speed limit and parallel uploads help spread it out.

## License and credits

MIT ([LICENSE](LICENSE)). The bundled UI SDK web components in `src/static/` are Apache-2.0. The Amazon Photos code started out in [vanessa/immich-amazon-sync](https://github.com/vanessa/immich-amazon-sync) and its forks; Folder-Amazon-Sync works on plain folders and needs no Immich.
