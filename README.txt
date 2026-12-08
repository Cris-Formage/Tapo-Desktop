The app is already pre-built (TapoDesktop-Setup-1.4.0.exe), the rest of the files are there for those who want to clone the repo and modify to their hearts' content.

TAPO DESKTOP - SELF-CONTAINED INSTALLER
=======================================

BUILD (once, on a Windows PC with internet):
  1. Install Python 3.11+  (python.org)  - tick "Add python.exe to PATH"
  2. Install Inno Setup 6  (https://jrsoftware.org/isdl.php)
  3. Double-click build.bat
  -> Output\TapoDesktop-Setup.exe

DISTRIBUTE / INSTALL:
  Copy TapoDesktop-Setup.exe anywhere. Double-click it. Choose the install folder,
  tick "Create a desktop shortcut", Install, done.
  Nothing else is needed on the target PC: Python and all libraries are inside.

NOTES
  - Saved devices and settings live in %APPDATA%\TapoDesktop and survive uninstall.
  - The installer is unsigned, so Windows SmartScreen may say "unknown publisher":
    click "More info" -> "Run anyway".
  - To update the app: edit tapo_desktop.py, run build.bat again.

WHAT'S IN THE APP
  - Tray: the X button hides the window; right-click the tray icon for quick
    device toggles or Quit. Launching the app again just shows the running window.
  - Shortcuts tab: pick a device + action + record a key combination (global,
    works while hidden). Profiles tab: saved brightness / temperature / color
    looks that shortcuts can apply to bulbs.
  - Settings tab: start with Windows, close-to-tray, notifications.
  - Updating: the installer closes the running app automatically.
  - Brightness shortcuts: for dimmable bulbs choose "Brightness up/down" plus a step
    (1-50 %). A Windows-volume-style overlay shows the level at the top-left of the
    screen; holding the key keeps adjusting.
  - Priority devices: tick "Priority device" on a card to get an "are you sure?" prompt
    before that device is toggled or turned off (shortcut, Toggle button or tray menu).
  - Account tab: Tapo email/password. Devices tab: Discover, "Add device..." (several IPs
    separated by commas) and Reconnect saved. The power tile on each card toggles the device
    (green = on, red = off, grey = toggling disabled).
  - "Disable toggling" on a card blocks every way of changing that device's power
    (tile, shortcuts, tray). "Priority" asks for confirmation first; it can also be set when
    creating a shortcut.
  - Discover: broadcasts on every real network adapter, then probes each address of your
    subnet directly (works around VPN/virtual adapters and firewalls dropping broadcast
    replies). Finding an IP by hand: Tapo app > device > gear icon > Device info.
  - Moving devices: each device is recognised by its permanent ID, not its IP address. If
    a saved device can't be reached at startup or stops answering, the app scans the subnet,
    finds it at its new address and reconnects it - priority, lock and shortcuts stay intact.
  - Notifications: clicking a tray notification brings up the main window.
