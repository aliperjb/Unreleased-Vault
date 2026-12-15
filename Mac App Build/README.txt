Unreleased Vault - Mac
======================

There are two ways to run it on a Mac. Most people want the first.


1. THE READY-MADE APP (nothing to install)
------------------------------------------
Open "Unreleased Vault.dmg", drag Unreleased Vault into Applications, done.
Python, ffmpeg and everything else are already inside it.

The first time you open it, macOS will say the developer cannot be verified.
That is because the app is not signed with a paid Apple developer certificate,
not because anything is wrong with it.

ON macOS SEQUOIA (15) AND NEWER
   1. Open the app once. macOS refuses - that is expected. Dismiss the box.
   2. Open System Settings -> Privacy & Security.
   3. Scroll to the bottom. There is a line about Unreleased Vault being
      blocked, with an "Open Anyway" button. Click it.
   4. Confirm. The app opens normally from then on.

ON macOS SONOMA (14) AND OLDER
   Right-click (or Control-click) the app  ->  Open  ->  Open
   Apple removed this shortcut in Sequoia, which is why the longer route
   above exists.

If macOS refuses even then, open Terminal and run:

   xattr -dr com.apple.quarantine "/Applications/Unreleased Vault.app"

NOTE: macOS recognises an app by its signature. An unsigned app can be
treated as new again after you ship an update, so the approval above may
need repeating each time a new version is installed. Signing the app with
an Apple Developer certificate is the only thing that removes this.


2. RUN IT FROM THIS FOLDER (for tinkering)
-------------------------------------------
Needs Python 3.9 or newer from python.org or Homebrew.
Double-click "Unreleased Vault.app" in the folder above this one. It starts the
app straight from the .py files, so any edit you make takes effect next launch.

The first launch downloads yt-dlp and ffmpeg into your user folder. It also
puts a copy of the app in ~/Applications so it shows up in Spotlight and the
Dock with the right icon.


IF YOU COPIED THIS FOLDER FROM A WINDOWS PC
-------------------------------------------
Windows does not keep the "this file may be run" flag, so the Mac will refuse
to start the app or the build script. Put it back once, in Terminal, from
inside the folder that holds app.py:

   chmod +x "Unreleased Vault.app/Contents/MacOS/Unreleased Vault"
   chmod +x "Mac App Build/Build Mac app.command"

Files sent through a .zip, AirDrop or a USB stick are affected the same way.
A .dmg built on a Mac is not - it keeps everything, so that is the better way
to hand the app to someone else.


BUILDING THE READY-MADE APP YOURSELF
------------------------------------
Double-click "Build Mac app.command".

It needs Python 3.9+ and an internet connection. The first run takes a few
minutes while it downloads the build tools; later runs are quicker. Everything
it downloads goes into:

   ~/Library/Application Support/Unreleased Vault/build-work

and nothing is installed into your system Python.

When it finishes you get, in "Mac App Build/output":

   Unreleased Vault.app     the app itself
   Unreleased Vault.dmg     the disk image to hand to other people
   built_version.txt        which version was built

Build on the same kind of Mac you are giving it to. A build made on an Apple
Silicon Mac (M1 and later) will not run on an older Intel Mac. A build made on
an Intel Mac runs on both, through Rosetta.


WHERE THINGS GO
---------------
Songs            ~/Music/Spotify Local Files
Spare copies     ~/Unreleased Vault Backups
Settings         ~/.soundcloud_vault.json
Log              ~/.soundcloud_vault.log
Downloads cache  ~/Unreleased Vault


IF IT WILL NOT START
--------------------
Open ~/.soundcloud_vault.log - the reason is usually the last line.

"Port 8765 is in use"      another copy is still running. The app normally
                           closes it by itself; if not, restart the Mac.
No window appears          the app opens in Chrome, Edge, Brave, Vivaldi or
                           Arc if you have one, otherwise in your normal
                           browser at http://127.0.0.1:8765
Songs will not play        check the log for a yt-dlp or ffmpeg message. The
                           first launch needs internet to fetch both.
