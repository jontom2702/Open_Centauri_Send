<p align="center">
  <img src="assets/icon.png" width="96" alt="Centauri COSMOS Send icon">
</p>

<h1 align="center">Centauri COSMOS Send</h1>

<p align="center">
  An OrcaSlicer plugin for the Elegoo Centauri Carbon running COSMOS firmware.<br>
  Pick which Canvas lane each filament uses when you send a print.
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/screenshot-dark.png">
    <img src="assets/screenshot.png" width="520" alt="The setup window shown when sending a print">
  </picture>
</p>

## What it does

Slicing a multicolor print on the Centauri Carbon usually means making the filaments in Orca match whatever is loaded in the Canvas, or fixing the mapping on the printer afterward. This plugin moves that step to the moment you send the print. A small window opens, you choose a lane for each filament the file uses, and the print starts from there.

It also adds a few options that apply to that one print only:

- **Quick resonance check.** Measures the X and Y axes and applies the result for this print.
- **Level the bed first.** Makes a fresh bed mesh before the print starts.
- **Purge old filament.** Purges into the waste tray before the print, with an optional length.
- **Timelapse.** Adds a frame at each layer change.

Nothing happens unless you switch it on, and **Send unchanged** sends the file exactly as Orca made it.

## Requirements

- OrcaSlicer 2.5 or later (the version with Python plugins)
- An Elegoo Centauri Carbon running [COSMOS](https://github.com/OpenCentauri/cosmos) (OpenCentauri). Stock Elegoo firmware is not supported.
- A printer profile with "Centauri" in its name, and the printer's IP address entered as the print host. The plugin talks to the printer through Moonraker on the normal web port.

## Install

**From the Orca Cloud plugin hub:** open **Plugins** in Orca's main menu, find *Centauri COSMOS Send*, and subscribe.

**From a file:** download `centauri_cosmos_send_any.py` from the [latest release](../../releases/latest). In Orca, open **Plugins**, use the arrow next to *Install plugin*, choose **Install local plugin**, and pick the file.

Orca may ask for permission when the plugin connects to your printer or edits the G-code. Approve those prompts, because the plugin can't work without them.

## Turn it on (one time)

Installing the plugin isn't enough. OrcaSlicer runs it only after you add it to your process profile.

![Set Process to Advanced, open Others, press Add plugin, pick Centauri COSMOS Send and press OK](assets/turn-it-on.webp)

1. In **Process**, set the switch to **Advanced**. The plugin box is hidden in Simple mode.
2. Open the **Others** tab and scroll down to **Slicing Pipeline Plugin**.
3. Press **Add plugin**, pick **Centauri COSMOS Send** and press **OK**.
4. Save the process profile so it stays on. If you use more than one process profile, do this for each.

## Using it

1. Slice as usual with your Centauri profile.
2. Click **Print**, then **Upload and Print**. The setup window opens and reads the printer.
3. Click a lane for each filament. **Auto match** picks the closest loaded lane for each one, matching the material first and then the colour.
4. Switch on any per-print options you want.
5. Click **Apply & send**.

The window won't let you continue if a chosen lane is empty, two filaments share a lane, the printer is busy, or AFC reports an error. The reason is shown in the window.

Lane changes are made on the printer with `SET_MAP`, the same as from the printer's own mapping screen, so they stay in place after the print.

## If nothing happens

The plugin shows as active as soon as it is installed, but it has no button or menu of its own. It runs when a print is sent to the printer, and only for a Centauri profile. Check that:

- It is added under **Process > Others > Slicing Pipeline Plugin** in the process profile you are using. This is the usual reason. See [Turn it on](#turn-it-on-one-time).
- The printer profile has "Centauri" in its name, such as the Elegoo Centauri Carbon profile.
- The printer's IP address is entered as the print host in the printer settings. Without one, Orca only offers **Export G-code**, and the plugin has nothing to send.
- You are clicking **Print** and then **Upload and Print**, not exporting a file.

## The options

**Quick resonance check.** Homes the printer, then measures X and Y with a sweep from 20 to 90 Hz, about 35 seconds per axis. The result is applied with `SET_INPUT_SHAPER`, so it holds for the current session only. Nothing is written to `printer.cfg`, Klipper doesn't restart, and your saved shaper values come back at the next restart. The camera is paused during the test and started again afterward. This needs a working accelerometer and a `[resonance_tester]` section in the printer config, which COSMOS normally includes. If a result looks wrong (outside 10 to 150 Hz), it isn't applied.

**Level the bed first.** Adds `BED_MESH_CALIBRATE` before `PRINT_START`, so the printer homes, heats and probes, and `PRINT_START` then loads the new mesh. This adds a few minutes. It is turned off in the window if your COSMOS settings already make a mesh every print.

**Purge old filament.** Adds `PURGE` after `PRINT_START`, once the nozzle is hot. It purges into the waste tray and cleans the nozzle. Leave the length empty to use the printer's own default, or enter 1 to 1000 mm. It is useful after switching filament.

**Timelapse.** Adds `TIMELAPSE_TAKE_FRAME` at each layer change. It appears only when the Moonraker timelapse component is installed, and turning it on also enables layer timelapse on the printer if it isn't already.

The plugin changes nothing else in the file. The extra lines above go in only when you switch the option on.

## Tested on

| System | Status |
| --- | --- |
| Windows with a Centauri Carbon on COSMOS | Used on real prints |
| Linux | Run inside OrcaSlicer 2.5.4 from slicing to upload, against a simulated printer. Not tried with a real printer. |
| macOS | Not tested |

The plugin is a single Python file with no dependencies, and it behaves the same on every system. If something doesn't work on Linux or macOS, please open an issue.

## Troubleshooting

The plugin writes `centauri_cosmos_send.log` in the folder where it is installed, which is inside Orca's `orca_plugins` folder. It shows each step and any error. Attach the end of it to bug reports.

| Message | What it means |
| --- | --- |
| Can't reach the printer | The IP in the printer profile is wrong, the printer is off, or the computer isn't on the same network. |
| Klipper isn't ready | The printer is starting up, in shutdown, or needs a firmware restart. |
| The printer is busy | A print is running or paused. Wait for it to finish before changing lanes. |
| AFC has an error | Clear the error on the printer first. |
| The window says the print is being sent unchanged because of "Use 3MF instead of G-code" | Turn that setting off in the printer profile under Basic information, then slice and send again. |
| The G-code doesn't call `PRINT_START` | Slice with the COSMOS profile. The bed mesh and purge options need it. |

## Limits

- Centauri Carbon on COSMOS only. It checks for "Centauri" in the printer profile and skips other printers.
- Up to four filaments, one for each Canvas lane.
- It prepares a print for the printer. It doesn't control a print once it starts.

## Reporting a problem

Open an [issue](../../issues/new/choose) and fill in the form. The log file helps more than anything else.

## License

[MIT](LICENSE). This is an independent project and is not affiliated with Elegoo or OpenCentauri.

Made by [Red Beard Custom Printing](https://www.redbeardcustomprinting.com).
