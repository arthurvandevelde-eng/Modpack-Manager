[README.md](https://github.com/user-attachments/files/35911879/README.md)
# Modpack Manager

A free, non-commercial desktop tool for personal use that helps Minecraft players build, test and maintain their own modpacks.

**Website:** https://arthurvandevelde-eng.github.io/Modpack-Manager

## What it does

- Create and manage **several modpacks**, each with its own Minecraft version and mod loader (Forge, NeoForge, Fabric, Quilt).
- **Search mods** through the CurseForge API, filtered by the pack’s Minecraft version and loader.
- Add mods with their **required dependencies** automatically, remove them, switch versions or update them.
- **Create a Prism Launcher instance** from the pack and launch it to check that the game starts.
- When the game crashes, **read the crash report and logs**, detect missing dependencies or incompatible versions, and try other mod versions automatically.
- Optional: ask Claude (Anthropic API, your own key) for help, only when a crash cannot be solved locally.

## How it uses the CurseForge API

- Used only to search mods, read file metadata and dependencies, and download files that authors allow to be distributed through the API.
- Downloaded files are cached locally, so the same file is never downloaded twice.
- Mods whose authors disable third-party downloads are never bypassed: the user is asked to download them manually from CurseForge.
- Request volume is low and driven by manual user actions.
- The tool does **not** redistribute mods or modpacks, does not run a server, does not collect any user data and is not monetized.
- Each user provides **their own free API key**, stored only in a local configuration file. No key is bundled with the tool.

## Requirements

- Python 3.9 or newer (Tkinter included). No other package is needed.
- [Prism Launcher](https://prismlauncher.org) with a Microsoft account already signed in.
- A free CurseForge API key from https://console.curseforge.com
- Optional: an Anthropic API key, only for the “ask Claude” option.

## Installation

1. Download `modpack_manager.py`.
2. Run it: `python modpack_manager.py`
3. Open the **Paramètres** (Settings) tab, paste your CurseForge API key, check the Prism paths and click **Enregistrer** (Save).

Data is stored in `~/ModpackManager`.

## Usage

1. **Modpacks** tab: create a pack and choose the Minecraft version and loader.
2. **Mods** tab: search, then double-click a mod to add it with its dependencies.
3. **Test & Réparation** tab: synchronize with Prism, run a test, or start the automatic repair.

Close Prism Launcher before running a test.

## Limitations

- Crashes that leave no trace in the logs, as well as lag or gameplay bugs, cannot be detected automatically.
- Large modpacks take several minutes to start, so each test can be long.
- NeoForge for Minecraft 1.20.1 requires the loader version to be entered manually.

## Disclaimer

Modpack Manager is an independent project. It is not affiliated with or endorsed by CurseForge, Overwolf, Mojang, Microsoft, Prism Launcher or Anthropic. Minecraft is a trademark of Mojang AB.
