# Unreleased Vault (formerly SoundCloud Vault)

An app on your computer with three tools:

1. **Unreleased Finder**
   - **Step 1, the list:** type an artist. The app finds their unreleased tracker (the Google Sheets list fans keep)
     through search engines and Reddit, or you paste the link yourself. Every unreleased song in it is listed
     right away, grouped by era. Songs the tracker marks as released, fake or unavailable are left out (and listed at the bottom).
   - **Step 2, the MP3s:** for every song it finds the best upload on SoundCloud (and YouTube when SoundCloud
     has nothing or only a snippet). Each row becomes playable (▶) and downloadable, straight into your
     Spotify Local Files folder. Songs with no upload show "No MP3 found", with a box to try your own search.
   - It only uses public SoundCloud/YouTube uploads. It doesn't follow tracker links to file-sharing sites.
2. **Link → MP3**: paste links (YouTube, SoundCloud, Audiomack, Bandcamp…) to save them as tagged MP3s.
3. **Silence Trimmer**: cuts long dead-air gaps ("skip to 1:00") out of your MP3s, keeping a backup.

## Setup (one time)
1. Install Python 3.9+ from python.org (on Windows, tick "Add Python to PATH").
2. Unzip this folder somewhere permanent, e.g. `Documents\Unreleased Vault`.
   (The desktop shortcut points here, so don't leave it in Downloads.)
3. Double-click **Unreleased Vault.pyw**. A loading screen appears. The first time, it installs
   the downloader and audio converter (about a minute). Then the app opens in its own window.
   It also adds an **Unreleased Vault** shortcut to your Desktop and Start menu, so you can use that from then on.
   - Mac: double-click **Unreleased Vault.app** (first time: right-click → Open).
4. Close the window to quit. If downloads are still running, they finish in the background first.

If something goes wrong, the loading screen shows the error with **Try again** and **View log** buttons.
You can also run **Troubleshoot - start with console (Windows).bat** to see every message.
The app keeps itself up to date (it updates yt-dlp every few days in the background).

## Getting the songs into Spotify
- **Desktop:** Spotify → Settings → Your Library → turn on **Show Local Files** → **Add a source** → pick the save folder.
- **Phone:** add the local songs to a playlist on desktop. On your phone, turn on **Local audio files** in Settings.
  Then, on the same Wi-Fi and logged into the same account, open that playlist and tap **Download**.
  (Spotify's mobile app can't import files on its own. It only syncs them from the desktop app.)

## Notes
- If searches or downloads start failing, SoundCloud probably changed something. Update yt-dlp with `pip install -U yt-dlp`
  (the start scripts do this automatically every launch).
- Some tracks are Go+ only or region-locked and only give a 30s preview.
- Only download music you're allowed to. Unreleased/leaked uploads are often posted without the artist's permission.
