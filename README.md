# Folder-Amazon-Sync

Folder-Amazon-Sync backs up a photo folder or share to [Amazon Photos](https://www.amazon.com/photos). It runs as a Docker container made for Unraid, and everything is set up in its web dashboard: Amazon sign-in, settings, progress and the log.

> [!WARNING]
> **Amazon Photos has no public API.** Folder-Amazon-Sync signs in the way Amazon's apps do and uses the endpoints of Amazon's own web app. Amazon can change or block this at any time, and it may conflict with Amazon's terms of use. Keep another backup and start with a dry run.

> [!CAUTION]
> **Never expose the dashboard to the internet.** It is made for your home network: it can change settings, delete photos on Amazon and holds your Amazon sign-in. Don't forward its port on your router or publish it through a reverse proxy, tunnel or similar. For access from outside, use a VPN (for example WireGuard or Tailscale) into your network. Set a dashboard password even on your LAN.

> [!IMPORTANT]
> **Start with an empty Amazon Photos library if you can.** Matching an existing library (photos, folders and albums already on Amazon) has had little real-world testing, and it can move photos into new folders and add them to albums of yours. See [Starting with an existing Amazon library](docs/guide.md#starting-with-an-existing-amazon-library).

**Coming soon to Unraid Community Applications.** Folder-Amazon-Sync is in active development, so updates can come often. Each one is listed in [CHANGELOG.md](CHANGELOG.md) and shown in the dashboard and in Unraid.

## Features

- **Backup or sync:** one-way backup (your folder is the master) or two-way sync, which also downloads photos added on Amazon, for example by the phone app. Each mode has its own settings for photos deleted on one side only: keep, delete, upload again, or ask.
- **Smart uploads:** only new and changed files are uploaded. Photos already on Amazon (same file) are linked instead, moved and renamed files keep their Amazon copy, and files still being copied in wait.
- **Folders and albums:** your folders are rebuilt on Amazon Drive, and each folder gets an Amazon Photos album (or one per main folder, or none), plus one album for everything, and a one-click action that makes albums from the folders already on Amazon. In two-way sync, a photo moved to another album on Amazon moves to that album's folder.
- **Conflicts tab:** photos deleted on one side only, that differ, or with a different namesake on Amazon wait for your decision, grouped by folder, with previews of both sides (HEIC and RAW included).
- **Verify contents:** compares every photo with its Amazon copy by checksum.
- **Safety:** a dry run first, deletions go to the Amazon trash, and limits hold back mass deletions (an unmounted share never empties your Amazon library).
- **Dashboard:** run now, pause and stop, live progress, a run summary listing every photo that was (or in a dry run would be) changed, the log, explained settings, themes and update notices.
- **Backup and restore** of everything the app has learned, so a new container carries on without a full first run, and a guarded **Delete everything on Amazon** and **Empty the Amazon trash** for a fresh start.
- **Fast repeat runs:** the Amazon library is remembered, so later runs only ask what changed. Upload hours, a speed limit and parallel uploads are available.

## Quick start on Unraid

1. Create the Data folder (the container runs as `99:100`):

   ```bash
   mkdir -p /mnt/user/appdata/folder-amazon-sync
   chown 99:100 /mnt/user/appdata/folder-amazon-sync && chmod 700 /mnt/user/appdata/folder-amazon-sync
   ```

2. Until it is in Community Applications, add the template, then go to **Docker → Add Container → Folder-Amazon-Sync**:

   ```bash
   wget -O /boot/config/plugins/dockerMan/templates-user/my-Folder-Amazon-Sync.xml \
     https://raw.githubusercontent.com/rcodehub/folder-amazon-sync/main/unraid/my-Folder-Amazon-Sync.xml
   ```

3. Set the **Photos folder**. It is read/write so that two-way sync can save photos from Amazon into it.
4. Start the container and open the **WebUI**. Set a password at the top of the **Settings** tab, and check the **Amazon site** (`amazon.com` unless your account is on .ca, .co.uk, .de, .fr, .it or .es).
5. Moving from another container? Restore its backup now (**Settings → Backup and restore**), before signing in.
6. Click **Sign in to Amazon** (below). Signing in starts the first run.
7. New installs start with **Dry run** on. Check the **Run summary**, then turn it off on the Settings tab.

## Sign in to Amazon

Folder-Amazon-Sync registers once as a device on your Amazon account and gets a fresh session before every run, so nothing expires.

1. On the dashboard, click **Sign in to Amazon**, then **Open Amazon sign-in**, and sign in (including the second step).
2. Amazon ends on a "page not found" page at `https://www.amazon.<site>/ap/maplanding?...`. That is expected: copy the full address.
3. Paste it and click **Finish sign-in**.

The device shows up in your Amazon account as "<first name>'s Audible for iPhone". The sign-in is stored in `/data/amazon_device.json` and gives full access to your Amazon account, so keep the Data folder private. To switch Amazon sites, sign out, change **Amazon site**, and sign in again. Without the dashboard: `docker exec -it Folder-Amazon-Sync python3 /app/folder_sync.py amazon-login`.

## How it works

- **Nothing in your folder is deleted or changed** unless you choose that on the Conflicts tab. Writes happen only for downloads in two-way sync or **Download from Amazon**, and for album moves in two-way sync.
- **By default nothing is deleted on Amazon.** One-way backup keeps photos you delete locally. Choose **Delete it on Amazon too** to mirror deletions to the Amazon trash, within the safety limits. When deletions are held back, the dashboard names the exact setting and value to change for one run.
Everything else (modes, the Conflicts tab, album moves, downloads, backup and restore, the safety limits and every setting) is in **[docs/guide.md](docs/guide.md)**. The dashboard's API and security model are in [docs/dashboard.md](docs/dashboard.md).

## Versions and updates

The dashboard shows the version and **"Update available"** when a newer release is out; nothing updates by itself (use **apply update** on Unraid's Docker tab). Image tags: `latest` (the template's), each version such as `1.2.0`, and `main`. How releases are made: [docs/guide.md](docs/guide.md#releasing-maintainers).

## Plain Docker

```bash
mkdir -p data && sudo chown 10001:10001 data && chmod 700 data
cp .env.example .env && chmod 600 .env   # optional starting values
docker run -d --name Folder-Amazon-Sync --restart unless-stopped --env-file .env \
  -p 127.0.0.1:8080:8080 -v ./data:/data -v /path/to/photos:/photos \
  ghcr.io/rcodehub/folder-amazon-sync:latest
```

Then open `http://<host>:8080` (publish the port on your LAN address instead of `127.0.0.1` if needed, never on the internet). The variables in `.env` only fill the Settings tab on the first start. `RUN_ONCE=true` runs a single sync and exits.

## Limitations

- Unofficial API (see the warning above). Start with a dry run.
- One folder and one Amazon account per container. Run a second container for more.
- The first run uploads every photo Amazon doesn't have yet. **Upload hours**, the speed limit and parallel uploads help spread it out.

## License

MIT ([LICENSE](LICENSE)), like the original project. The bundled UI SDK web components in `src/static/` are Apache-2.0. Folder-Amazon-Sync is the folder-only edition of [rcodehub/immich-amazon-sync](https://github.com/rcodehub/immich-amazon-sync), itself built from [vanessa/immich-amazon-sync](https://github.com/vanessa/immich-amazon-sync) and its forks.
