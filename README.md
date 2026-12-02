# Obelisk Companion

A Windows companion for Idle Obelisk Miner in Google Play Games. [Download Obelisk Companion for Windows](https://github.com/Soer907c/obelisk-companion/releases/latest/download/Obelisk-Companion-Windows.zip).

- **Obelisk fights** — Repeat fights, track damage, and stop after a time limit, a fight limit, or when the obelisk falls.
- **Relic rerolls** — Check your current result, calculate your odds, and reroll for your divine targets. Set a gem budget or enter **0** for unlimited rerolls.

## Get started on Windows

1. Install 64-bit Python 3.13 with Tkinter. Select **Add python.exe to PATH** during setup.
2. Extract the downloaded ZIP. Open PowerShell in the folder containing **Start Obelisk.cmd** and run:

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

3. Open the game in landscape mode and double-click **Start Obelisk.cmd**.

## Start and stop

Choose **Obelisk fights** or **Relic rerolls** and set your limits. For rerolls, open your relic result in the game first.

With Companion in focus, press **F8** to start the selected feature. Companion brings the game forward. Press **F8** again to stop, even while the game has focus.

## Update

**Downloaded the ZIP?** Close Companion, download the new ZIP, extract it into a fresh folder, and repeat the two setup commands there. Start Companion from the new folder. Your saved settings carry over.

**Using Git?** Close Companion and run these commands from your clone on `main`:

```powershell
git pull --ff-only origin main
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```
