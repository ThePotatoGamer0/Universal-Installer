# Universal-Installer

Install apps like Steam on Windows without administrator rights. They go into your
own Documents folder and get Start menu shortcuts, so you can use them like any
other program.

## Download

Grab **[`Install-Universal-Installer.bat`](Install-Universal-Installer.bat)** and
double-click it, or get it from the [website](https://install.potatogamer.uk).

Want to check what's supported first? See the
[app list](https://install.potatogamer.uk/apps).

## What it does

- Installs apps under your account, so no admin password is needed.
- Adds Start menu shortcuts automatically.
- Keeps apps updated when they can't update themselves.
- Downloads anything missing, such as Python or 7-Zip.

## How to use it

1. Download the file with the button above.
2. Double-click it.
3. Pick the apps you want from the list.

You can type numbers to choose what to install:

- `1,3,5-9` picks several apps (ranges work)
- `/steam` searches by name
- `n` and `p` move between pages when the list is long
- `e` finishes and starts installing

If Windows shows an "unknown publisher" prompt, click More info, then Run anyway.
The file is plain text, so you can open it in Notepad and read it first.

If you already use a terminal you can run `python setup_apps.py` instead.

## Where things go

Apps install to **`Documents\Apps`** by default, with shortcuts in your Start menu.
Everything the installer keeps (its own files, tools, logs and the apps themselves)
stays inside that folder, so you can back it up or remove it whenever you like. The
only things kept elsewhere are the Start menu shortcuts (and desktop shortcuts, if
you enable them), and they are all listed in `install_log.json`.

## Questions

**Where do the apps go?** By default to `%USERPROFILE%\Documents\Apps`. You can copy
or delete that folder yourself.

**Do I need to install anything first?** No. If Python is already installed it will
be used. If not, the installer sets up its own copy.

**How do updates work?** Apps that update themselves, like Steam, are installed once
and left alone. Other apps can be updated with an optional check that runs when
Windows starts.

**Can I remove an app?** Run the installer again and choose Uninstall from the menu.
It removes the app and its shortcuts.

**Is it safe?** Yes. It's a plain, readable script that runs entirely on your own
machine, and it never asks for admin rights.

---

Adding an app, using the command line, or working on the code? See
**[TECHNICAL.md](TECHNICAL.md)**.
